"""
Properties of the gas a transaction pays as its top frame is set up.

From [EIP-2780] the costs that depend on state leave the intrinsic cost
and are charged before the first instruction runs: the account a transfer
or a creation brings into being, and the access to the code a delegated
recipient points at. The framework prices both, and the spec must spend
exactly that much gas and run out with one less.

[EIP-2780]: https://eips.ethereum.org/EIPS/eip-2780
"""

from functools import partial

import pytest
from execution_testing import (
    AuthorizationTuple,
    Op,
    RecipientType,
)
from execution_testing.forks import Fork
from hypothesis import assume, given
from hypothesis import strategies as st

from ethereum.state import Address
from ethereum_spec_tools.forks import Hardfork

from .forks import requires, targets
from .spec_api import (
    state_gas_left,
)
from .strategies import (
    DELEGATION_PREFIX,
    addresses,
    ints,
    private_keys,
)
from .top_level import (
    AUTHORIZES,
    DELEGATE,
    DELEGATE_CODE,
    RECIPIENT,
    RECIPIENTS,
    SIGNER,
    top_frame,
    warm_at_the_start,
)

pytestmark = requires(lambda fork: fork.is_eip_enabled(2780))


@targets("vm.interpreter.create_evm")
@pytest.mark.parametrize("gas_side", ["exact", "one_short"])
@given(data=st.data())
def test_top_frame_charges_match_the_framework(
    fork: Fork, spec: Hardfork, gas_side: str, data: st.DataObject
) -> None:
    """
    Setting up the top frame spends exactly the execution and state gas
    the framework prices for the recipient the transaction finds, and
    runs out with one gas less.
    """
    creates = data.draw(st.booleans())
    recipient_type = data.draw(st.sampled_from(sorted(RECIPIENTS, key=str)))
    value = data.draw(st.sampled_from([0, 1]))
    delegate_warm = data.draw(st.booleans())
    payload = data.draw(
        st.sampled_from([b"", bytes(Op.STOP), bytes(Op.JUMPDEST + Op.STOP)])
    )
    # EIP-684: a creation needs a target without code.
    assume(not creates or not RECIPIENTS[recipient_type])

    execution_gas = fork.transaction_top_frame_execution_gas(
        contract_creation=creates,
        recipient_type=recipient_type,
        delegation_warm=delegate_warm,
    )
    state_gas = fork.transaction_top_frame_state_gas(
        # The framework prices a creation for a fresh target, and one
        # that already exists is not a new account.
        contract_creation=creates
        and recipient_type == RecipientType.EMPTY_ACCOUNT,
        sends_value=value > 0,
        recipient_type=recipient_type,
    )
    reservoir = data.draw(ints(2 * state_gas))
    needed = execution_gas + max(0, state_gas - reservoir)
    assume(gas_side == "exact" or needed > 0)

    set_up = partial(
        top_frame,
        spec,
        recipient_type,
        creates=creates,
        value=value,
        delegate_warm=delegate_warm,
        reservoir=reservoir,
        payload=payload,
    )
    if gas_side == "one_short":
        with pytest.raises(spec.module("vm.exceptions").OutOfGasError):
            set_up(gas_left=needed - 1)
        return

    evm, meter = set_up(gas_left=needed)
    assert int(meter.gas_left) == 0
    assert state_gas_left(meter) == max(0, reservoir - state_gas)
    # A creation runs the transaction's data as its code, on no input,
    # and a call runs the recipient's code on the data.
    assert int(evm.value) == value
    assert evm.call_data == (b"" if creates else payload)
    delegated = recipient_type == RecipientType.DELEGATION_7702 and not creates
    # The code's address is where a precompile would be looked up.
    if creates:
        assert evm.code == payload
        assert evm.code_address is None
    elif delegated:
        assert evm.code == DELEGATE_CODE
        assert evm.code_address == DELEGATE
    else:
        assert evm.code == (RECIPIENTS[recipient_type] or b"")
        assert evm.code_address == RECIPIENT
    warm = warm_at_the_start(fork)
    if delegated or delegate_warm:
        warm.add(DELEGATE)
    assert evm.accessed_addresses == warm


@targets("vm.interpreter.create_evm")
@pytest.mark.parametrize("gas_side", ["exact", "one_short"])
@given(
    key=private_keys,
    target=addresses().filter(lambda address: any(address)),
    exists=st.booleans(),
    data=st.data(),
)
def test_top_frame_applies_an_authorization(
    fork: Fork,
    spec: Hardfork,
    gas_side: str,
    key: int,
    target: Address,
    exists: bool,
    data: st.DataObject,
) -> None:
    """
    A transaction's authorization is applied as its top frame is set up:
    the frame spends what the framework prices for it, runs out with one
    gas less, starts with the authority warm, and keeps the charge when
    the frame is later rolled back.
    """
    authorization = AuthorizationTuple(
        chain_id=0,
        address=target,
        nonce=0,
        secret_key=key,
        creates_account=not exists,
        first_write=True,
        writes_delegation=True,
    )
    assert authorization.signer is not None
    assume(authorization.signer not in warm_at_the_start(fork))
    execution_gas = fork.transaction_top_frame_execution_gas(
        authorizations=[authorization]
    )
    state_gas = fork.transaction_top_frame_state_gas(
        authorizations=[authorization]
    )
    reservoir = data.draw(ints(2 * state_gas))
    needed = execution_gas + max(0, state_gas - reservoir)

    # A call to a contract without value, which costs nothing to set up.
    set_up = partial(
        top_frame,
        spec,
        RecipientType.CONTRACT,
        reservoir=reservoir,
        authority=(authorization, exists),
    )
    if gas_side == "one_short":
        with pytest.raises(spec.module("vm.exceptions").OutOfGasError):
            set_up(gas_left=needed - 1)
    elif gas_side == "exact":
        evm, meter = set_up(gas_left=needed)
        left = (0, max(0, reservoir - state_gas))
        assert (int(meter.gas_left), state_gas_left(meter)) == left
        authority = Address(authorization.signer)
        assert evm.accessed_addresses == warm_at_the_start(fork) | {authority}
        # EIP-7702: a delegation outlives a transaction that reverts, so
        # rolling the frame back returns none of what it cost.
        spec.module("vm.gas").restore_state_gas(meter)
        assert (int(meter.gas_left), state_gas_left(meter)) == left
    else:
        raise ValueError(f"unknown gas side: {gas_side}")


@targets("vm.interpreter.create_evm")
@given(
    recipient_type=st.sampled_from(
        [RecipientType.CONTRACT, RecipientType.DELEGATION_7702]
    ),
    value=st.sampled_from([0, 1]),
    gas=ints(1 << 24),
)
def test_creation_onto_code_collides(
    spec: Hardfork, recipient_type: RecipientType, value: int, gas: int
) -> None:
    """A creation whose target holds code fails, whatever gas it has."""
    with pytest.raises(spec.module("vm.exceptions").AddressCollision):
        top_frame(
            spec,
            recipient_type,
            creates=True,
            value=value,
            gas_left=gas,
            reservoir=gas,
        )


@targets("vm.interpreter.create_evm")
@given(value=ints(2**128), gas=ints(1_000_000))
def test_creation_onto_a_nonce_collides(
    spec: Hardfork, value: int, gas: int
) -> None:
    """EIP-684: a creation whose target has a nonce and no code fails."""
    with pytest.raises(spec.module("vm.exceptions").AddressCollision):
        top_frame(
            spec,
            RecipientType.EOA,
            creates=True,
            value=value,
            gas_left=gas,
            reservoir=gas,
            recipient_nonce=1,
        )


@targets("vm.interpreter.create_evm")
def test_a_delegate_with_no_account_is_cold_and_then_warm(
    fork: Fork, spec: Hardfork
) -> None:
    """
    EIP-7702: a delegate that has no account costs a cold access like
    any other, and is warm from then on.
    """
    needed = fork.transaction_top_frame_execution_gas(
        recipient_type=RecipientType.DELEGATION_7702, delegation_warm=False
    )
    evm, meter = top_frame(
        spec,
        RecipientType.DELEGATION_7702,
        gas_left=needed,
        reservoir=0,
        delegate_code=None,
    )

    assert int(meter.gas_left) == 0
    assert evm.accessed_addresses == warm_at_the_start(fork) | {DELEGATE}


@targets("vm.interpreter.create_evm")
def test_a_delegate_the_transaction_authorizes_is_warm_and_delegated(
    fork: Fork, spec: Hardfork
) -> None:
    """
    EIP-7702: authorizations apply before the recipient's delegation is
    followed. A delegate that is one of the transaction's authorities is
    warm by then, and holds the delegation the authorization wrote.
    """
    needed = fork.transaction_top_frame_execution_gas(
        recipient_type=RecipientType.DELEGATION_7702,
        delegation_warm=True,
        authorizations=[AUTHORIZES],
    )
    state_gas = fork.transaction_top_frame_state_gas(
        authorizations=[AUTHORIZES]
    )
    evm, meter = top_frame(
        spec,
        RecipientType.DELEGATION_7702,
        gas_left=needed,
        reservoir=state_gas,
        recipient_code=DELEGATION_PREFIX + SIGNER,
        authority=(AUTHORIZES, True),
    )

    assert int(meter.gas_left) == 0
    assert evm.code_address == SIGNER
    assert evm.code == DELEGATION_PREFIX + DELEGATE
