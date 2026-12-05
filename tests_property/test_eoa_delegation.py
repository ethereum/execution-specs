"""
Properties of EIP-7702 authorizations and delegation indicators.

The framework signs each authorization, so its authority is known apart
from the spec. The per-authorization check is then pinned on both sides of
each of EIP-7702's rules, from an authorization that passes them all.
"""

from dataclasses import dataclass, replace
from types import ModuleType
from typing import Any, Callable, Dict, Optional, Set, Tuple

import pytest
from ethereum_types.numeric import U64, U256
from execution_testing import AuthorizationTuple
from execution_testing.forks import Fork
from hypothesis import assume, given
from hypothesis import strategies as st

from ethereum.exceptions import InvalidSignatureError
from ethereum.state import Address
from ethereum.state_mpt import State
from ethereum_spec_tools.forks import Hardfork

from .forks import requires, targets
from .spec_api import (
    add_account,
    block_state_with,
    call_environment,
    gas_meter,
    spec_authorization,
    state_gas_left,
    validate_authorization,
    zeroed,
)
from .strategies import (
    CONTRACT_CODE,
    DELEGATION_PREFIX,
    HIGHEST_R,
    MAX_U64,
    MAX_U256,
    SIGNATURE_BREAKS,
    addresses,
    highest_s,
    ints,
    private_keys,
)

# Each rule flips at its bound, so the first values past it and the top of
# the field are the offsets that matter.
OFFSETS = st.sampled_from([0, 1, 2, 2**64, MAX_U256])


@pytest.fixture(scope="session")
def delegation(spec: Hardfork) -> ModuleType:
    """Return the EIP-7702 module of the fork under test."""
    return spec.module("vm.eoa_delegation")


@targets("vm.eoa_delegation.recover_authority")
@pytest.mark.parametrize("break_name", sorted(SIGNATURE_BREAKS))
@given(
    chain_id=ints(MAX_U256),
    address=addresses(),
    nonce=ints(MAX_U64),
    key=private_keys,
    offset=OFFSETS,
)
def test_authority_signature_values_past_their_bounds_are_rejected(
    fork: Fork,
    spec: Hardfork,
    delegation: ModuleType,
    break_name: str,
    chain_id: int,
    address: Address,
    nonce: int,
    key: int,
    offset: int,
) -> None:
    """
    A signed authorization recovers the framework's signer, also with the
    largest `s` EIP-2 allows or the largest `r` of a curve point, and is
    rejected with one signature value at or past its bound.
    """
    framework = AuthorizationTuple(
        chain_id=chain_id, address=address, nonce=nonce, secret_key=key
    )
    auth = spec_authorization(spec.module("fork_types"), framework)
    assert delegation.recover_authority(auth) == framework.signer
    delegation.recover_authority(replace(auth, s=U256(highest_s(fork))))
    delegation.recover_authority(replace(auth, r=U256(HIGHEST_R)))

    with pytest.raises(InvalidSignatureError):
        broken = SIGNATURE_BREAKS[break_name](auth, fork=fork, offset=offset)
        delegation.recover_authority(broken)


@targets("vm.eoa_delegation.get_delegated_code_address")
@given(
    address=addresses(),
    extra=st.binary(min_size=1, max_size=1),
    index=st.integers(0, len(DELEGATION_PREFIX) - 1),
    flip=st.integers(1, 255),
)
def test_only_a_delegation_indicator_names_an_address(
    delegation: ModuleType,
    address: Address,
    extra: bytes,
    index: int,
    flip: int,
) -> None:
    """
    The 23 bytes `0xef0100 || address` name `address`, and one byte fewer,
    one byte more or any other prefix name nothing.
    """
    indicator = DELEGATION_PREFIX + address
    other_prefix = bytearray(DELEGATION_PREFIX)
    other_prefix[index] ^= flip

    assert delegation.get_delegated_code_address(indicator) == address
    assert delegation.get_delegated_code_address(indicator[:-1]) is None
    assert delegation.get_delegated_code_address(indicator + extra) is None
    assert (
        delegation.get_delegated_code_address(bytes(other_prefix) + address)
        is None
    )


@dataclass(frozen=True)
class Authority:
    """The chain, an authorization's fields, and its authority's account."""

    chain_id: int
    authorization_chain_id: int
    authorization_nonce: int
    nonce: int
    code: bytes


@dataclass(frozen=True)
class Case:
    """One change from a valid authorization, and the check's verdict."""

    valid: bool
    warmed: bool
    """Whether the check adds the authority to the accessed addresses."""
    change: Callable[[Authority], Authority]
    signature: Callable[[Any], Any] = lambda authorization: authorization
    """Change the signed authorization, for a signature no key produces."""


# EIP-7702 checks the chain id (step 1), the nonce cap (step 2) and the
# signature (step 3), then warms the authority (step 4) before it checks the
# authority's code (step 5) and nonce (step 6). Only those last two failures
# leave the authority warm.
CASES: Dict[str, Case] = {
    "chain_id_zero": Case(
        True, True, lambda a: replace(a, authorization_chain_id=0)
    ),
    "chain_id_one_above": Case(
        False,
        False,
        lambda a: replace(a, authorization_chain_id=a.chain_id + 1),
    ),
    "chain_id_one_below": Case(
        False,
        False,
        lambda a: replace(a, authorization_chain_id=a.chain_id - 1),
    ),
    "nonce_at_the_last_valid": Case(
        True,
        True,
        lambda a: replace(
            a, authorization_nonce=MAX_U64 - 1, nonce=MAX_U64 - 1
        ),
    ),
    "nonce_at_the_limit": Case(
        False,
        False,
        lambda a: replace(a, authorization_nonce=MAX_U64, nonce=MAX_U64),
    ),
    "authority_nonce_one_above": Case(
        False, True, lambda a: replace(a, nonce=a.nonce + 1)
    ),
    "authority_nonce_one_below": Case(
        False, True, lambda a: replace(a, nonce=a.nonce - 1)
    ),
    "authority_delegated": Case(
        True,
        True,
        lambda a: replace(a, code=DELEGATION_PREFIX + b"\x01" * 20),
    ),
    "authority_is_a_contract": Case(
        False, True, lambda a: replace(a, code=CONTRACT_CODE)
    ),
    # A signature that recovers no authority skips the authorization and
    # does not fail the transaction.
    "signature_r_zero": Case(
        False, False, lambda a: a, signature=SIGNATURE_BREAKS["r_zero"]
    ),
    "signature_y_parity_past_one": Case(
        False,
        False,
        lambda a: a,
        signature=lambda authorization: SIGNATURE_BREAKS["y_parity_past_one"](
            authorization, offset=0
        ),
    ),
}


def check(
    spec: Hardfork,
    authority: Authority,
    address: Address,
    key: int,
    signature: Callable[[Any], Any] = lambda authorization: authorization,
) -> Tuple[AuthorizationTuple, Optional[Address], Set[Address]]:
    """
    Sign an authorization for `authority` and run the spec's check of it,
    returning the framework's authorization, the authority the spec
    recovers, and the addresses the check warms.
    """
    vm = spec.module("vm")
    tracker = spec.module("state_tracker")
    framework = AuthorizationTuple(
        chain_id=authority.authorization_chain_id,
        address=address,
        nonce=authority.authorization_nonce,
        secret_key=key,
    )
    assert framework.signer is not None

    block_state = block_state_with(
        tracker,
        framework.signer,
        nonce=authority.nonce,
        balance=0,
        code=authority.code,
    )
    block_env = zeroed(
        vm.BlockEnvironment,
        state=block_state,
        chain_id=U64(authority.chain_id),
    )
    tx_env = zeroed(
        vm.TransactionEnvironment,
        state=tracker.TransactionState(parent=block_state),
    )
    auth = signature(spec_authorization(spec.module("fork_types"), framework))
    return framework, *validate_authorization(vm, block_env, tx_env, auth)


@targets("vm.eoa_delegation.validate_authorization")
@pytest.mark.parametrize("case_name", sorted(CASES))
@given(
    # One below the chain's id must not be 0, which every chain accepts.
    chain_id=ints(MAX_U64).filter(lambda chain_id: chain_id > 1),
    address=addresses(),
    nonce=ints(MAX_U64 - 1),
    key=private_keys,
)
def test_authorization_rule_boundary(
    spec: Hardfork,
    case_name: str,
    chain_id: int,
    address: Address,
    nonce: int,
    key: int,
) -> None:
    """
    An authorization for the chain at its authority's nonce, from an
    account without code, is valid, and the case's change keeps it valid
    or makes the check return None, warming the authority when EIP-7702
    says it does.
    """
    case = CASES[case_name]
    valid = Authority(
        chain_id=chain_id,
        authorization_chain_id=chain_id,
        authorization_nonce=nonce,
        nonce=nonce,
        code=b"",
    )
    framework, authority, warmed = check(spec, valid, address, key)
    assert authority == framework.signer
    assert warmed == {framework.signer}

    changed = case.change(valid)
    assume(changed.nonce >= 0)
    framework, authority, warmed = check(
        spec, changed, address, key, case.signature
    )
    assert authority == (framework.signer if case.valid else None)
    assert warmed == ({framework.signer} if case.warmed else set())


# EIP-7702: an authorization for the zero address clears the delegation.
CLEARING_ADDRESS = Address(b"\x00" * 20)
STARTING_CODE = {
    "none": b"",
    "delegated": DELEGATION_PREFIX + b"\x02" * 20,
    "contract": CONTRACT_CODE,
}


@dataclass
class ModelAuthority:
    """An authority's account as the model tracks it."""

    exists: bool
    nonce: int
    code: bytes
    delegated_before: bool
    delegation_set: bool = False
    write_paid: bool = False


@targets("vm.eoa_delegation.set_delegation")
@requires(lambda fork: fork.state_gas_reservoir_enabled())
@pytest.mark.parametrize("gas_side", ["exact", "one_short"])
@given(data=st.data())
def test_set_delegation_applies_and_charges(
    fork: Fork, spec: Hardfork, gas_side: str, data: st.DataObject
) -> None:
    """
    Each valid authorization sets or clears its authority's delegation and
    bumps its nonce, charging a new account (state gas) for an authority
    that did not exist, one account write (execution gas) per authority
    the transaction has not paid to write, and a delegation indicator
    (state gas) the first time the transaction sets one on an authority
    that had none before it, as EIP-2780's "EIP-7702 authorization
    processing" section sets them. The charges spend exactly the gas
    given, and one less runs out.
    """
    vm = spec.module("vm")
    tracker = spec.module("state_tracker")
    gas = spec.module("vm.gas")
    keys = data.draw(
        st.lists(private_keys, min_size=1, max_size=3, unique=True)
    )
    signers = [
        Address(
            AuthorizationTuple(
                chain_id=0, address=0, nonce=0, secret_key=k
            ).signer
        )
        for k in keys
    ]
    assume(len(set(signers)) == len(signers))

    block_state = tracker.BlockState(pre_state=State())
    model: Dict[Address, ModelAuthority] = {}
    for signer in signers:
        start = data.draw(st.sampled_from(["missing", *STARTING_CODE]))
        code = STARTING_CODE.get(start, b"")
        nonce = 0 if start == "missing" else data.draw(st.integers(0, 3))
        model[signer] = ModelAuthority(
            exists=start != "missing",
            nonce=nonce,
            code=code,
            delegated_before=start == "delegated",
            write_paid=data.draw(st.booleans()),
        )
        if start != "missing":
            # EIP-7523: an account that exists is never empty.
            add_account(block_state, signer, nonce=nonce, balance=1, code=code)
    paid = {signer for signer in signers if model[signer].write_paid}

    # The delegation indicator is charged once per authority, so some
    # lists open by setting the first authority's delegation twice, or by
    # clearing and setting again one it held before the transaction.
    set_twice = data.draw(st.booleans(), label="set twice")
    authorizations = []
    for position in range(data.draw(st.integers(2 if set_twice else 1, 4))):
        if set_twice and position < 2:
            index = 0
            account = model[signers[index]]
            if position == 0 and account.delegated_before:
                target = CLEARING_ADDRESS
            else:
                target = data.draw(
                    addresses().filter(lambda a: a != CLEARING_ADDRESS)
                )
            nonce = account.nonce
        else:
            index = data.draw(st.integers(0, len(keys) - 1))
            account = model[signers[index]]
            target = data.draw(
                st.one_of(st.just(CLEARING_ADDRESS), addresses())
            )
            nonce = account.nonce + data.draw(st.sampled_from([0, 0, 1]))
        refused = account.code and not account.code.startswith(
            DELEGATION_PREFIX
        )
        applies = not refused and nonce == account.nonce
        sets = applies and target != CLEARING_ADDRESS
        # What the framework prices an authorization by.
        authorizations.append(
            AuthorizationTuple(
                chain_id=0,
                address=target,
                nonce=nonce,
                secret_key=keys[index],
                creates_account=applies and not account.exists,
                first_write=applies and not account.write_paid,
                writes_delegation=sets
                and not account.delegated_before
                and not account.delegation_set,
            )
        )
        if not applies:
            continue
        account.delegation_set = account.delegation_set or sets
        account.code = DELEGATION_PREFIX + target if sets else b""
        account.exists = account.write_paid = True
        account.nonce += 1
    execution_gas = fork.transaction_top_frame_execution_gas(
        authorizations=authorizations
    )
    state_gas = fork.transaction_top_frame_state_gas(
        authorizations=authorizations
    )

    reservoir = data.draw(ints(2 * state_gas))
    needed = execution_gas + max(0, state_gas - reservoir)
    assume(gas_side == "exact" or needed > 0)
    gas_left = needed if gas_side == "exact" else needed - 1
    meter = gas_meter(gas, gas_left, reservoir)
    tx_state = tracker.TransactionState(parent=block_state)
    tx_env = call_environment(
        vm,
        recipient=bytes(20),
        state=tx_state,
        authorizations=tuple(
            spec_authorization(spec.module("fork_types"), a)
            for a in authorizations
        ),
        accounts_with_paid_writes=set(paid),
    )
    block_env = zeroed(vm.BlockEnvironment, state=block_state, chain_id=U64(1))

    if gas_side == "one_short":
        with pytest.raises(spec.module("vm.exceptions").OutOfGasError):
            vm.eoa_delegation.set_delegation(block_env, tx_env, meter)
        return

    warmed = vm.eoa_delegation.set_delegation(block_env, tx_env, meter)
    assert warmed == {Address(a.signer) for a in authorizations}
    assert int(meter.gas_left) == 0
    assert state_gas_left(meter) == max(0, reservoir - state_gas)
    for signer, account in model.items():
        assert tracker.account_exists(tx_state, signer) == account.exists
        if account.exists:
            actual = tracker.get_account(tx_state, signer)
            assert int(actual.nonce) == account.nonce
            assert tracker.get_code(tx_state, actual.code_hash) == account.code
    assert tx_env.accounts_with_paid_writes == {
        signer for signer, account in model.items() if account.write_paid
    }
