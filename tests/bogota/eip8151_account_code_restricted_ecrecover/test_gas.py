"""
Tests for the account access that ecrecover charges for, under
[EIP-8151: Account Code Restricted ecRecover](https://eips.ethereum.org/EIPS/eip-8151).

A recovery is charged an account access to the recovered address and a code
read on top of the base fee, before the account is read. Without the gas for
these the call runs out of gas: it neither warms the address nor reads the
account, and an address that was already warm stays warm.

The base fee is two warm accesses below the flat fee ecrecover charged
before, so that recovering a warm address costs that flat fee and a caller
that forwards it as a fixed amount still recovers a warm signer.
"""

from typing import Callable

import pytest
from execution_testing import (
    EOA,
    AccessList,
    Account,
    Alloc,
    AuthorizationTuple,
    BalAccountExpectation,
    Block,
    BlockAccessListExpectation,
    BlockchainTestFiller,
    Bytecode,
    CodeGasMeasure,
    Environment,
    Fork,
    Op,
    StateTestFiller,
    Storage,
    Transaction,
    TransactionException,
    TransactionReceipt,
)

from ...frontier.precompiles.spec import EcrecoverInput
from .helpers import (
    CONTRACT_CODE,
    DIGEST,
    INPUT_SIZE,
    LEGACY_FIXED_GAS,
    OUTPUT_OFFSET,
    SECP256K1_GX,
    SECP256K1N,
    SENTINEL,
    fund_signer,
    recover,
    signed_input,
    signed_input_ending_in_zero,
    store_metered_recovery,
)
from .spec import Spec, ref_spec_8151

REFERENCE_SPEC_GIT_PATH = ref_spec_8151.git_path
REFERENCE_SPEC_VERSION = ref_spec_8151.version

pytestmark = pytest.mark.valid_from("EIP8151")

warmed_by_cases = pytest.mark.parametrize(
    "warmed_by",
    [
        pytest.param(None, id="cold"),
        pytest.param("access-list", id="access-list"),
        pytest.param("balance", id="balance"),
        pytest.param("ecrecover", id="prior-recovery"),
    ],
)
"""Ways the signer is warmed before the recovery under test, if at all."""


def warm_signer(
    warmed_by: str | None, signer: EOA
) -> tuple[Bytecode, list[AccessList] | None]:
    """
    Return the code that warms the signer before the recovery under test,
    run once the input is in memory, and the transaction's access list.
    """
    if warmed_by is None:
        return Bytecode(), None
    elif warmed_by == "access-list":
        # An access list warms the signer without reading it.
        return Bytecode(), [AccessList(address=signer, storage_keys=[])]
    elif warmed_by == "balance":
        return Op.POP(Op.BALANCE(signer)), None
    elif warmed_by == "ecrecover":
        # A recovery warms the signer whether it is returned or withheld.
        return Op.POP(recover(ret_size=0)), None
    else:
        raise ValueError(f"unknown warmed_by: {warmed_by}")


def fund_signer_as(pre: Alloc, signer_code: str) -> EOA:
    """Fund a signer holding the kind of code the case names."""
    if signer_code == "balance-only":
        return pre.fund_eoa()
    elif signer_code == "delegated":
        return pre.fund_eoa(delegation=pre.deploy_contract(Op.STOP))
    elif signer_code == "contract":
        return pre.fund_eoa(code=CONTRACT_CODE)
    else:
        raise ValueError(f"unknown signer_code: {signer_code}")


signer_code_cases = pytest.mark.parametrize(
    "signer_code",
    [
        pytest.param("balance-only", id="balance-only"),
        pytest.param("delegated", id="delegated"),
        pytest.param(
            "contract", id="contract", marks=pytest.mark.pre_alloc_mutable
        ),
    ],
)
"""Signers that are returned, and one that is withheld for its code."""


@pytest.mark.parametrize(
    "priced_as_recovered,gas_delta,call_succeeds",
    [
        pytest.param(True, 1, True, id="one-spare"),
        pytest.param(True, 0, True, id="exact"),
        pytest.param(True, -1, False, id="access-minus-one"),
        # The base fee alone, which pays for a failed recovery only.
        pytest.param(False, 0, False, id="base"),
        pytest.param(False, -1, False, id="base-minus-one"),
    ],
)
@signer_code_cases
@warmed_by_cases
@pytest.mark.with_all_call_opcodes
def test_exact_gas_boundary(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    call_opcode: Op,
    warmed_by: str | None,
    signer_code: str,
    priced_as_recovered: bool,
    gas_delta: int,
    call_succeeds: bool,
) -> None:
    """
    Test that a recovery succeeds with exactly the base fee plus the access
    to the recovered address and the code read, and runs out of gas with one
    less or with the base fee alone, spending all it was given, however
    the signer was warmed.
    """
    signer = fund_signer_as(pre, signer_code)
    address_warm = warmed_by is not None
    warming_code, access_list = warm_signer(warmed_by, signer)
    # A withheld address returns empty output, as does a call that runs out
    # of gas, leaving the sentinel.
    if call_succeeds and signer_code != "contract":
        output_word = int.from_bytes(signer)
    else:
        output_word = SENTINEL

    # A withheld address is charged like a returned one, code read included;
    # only a failed recovery skips the access.
    call_gas = (
        fork.ecrecover_gas(
            recovered=priced_as_recovered, address_warm=address_warm
        )
        + gas_delta
    )

    storage = Storage()
    caller = pre.deploy_contract(
        Op.CALLDATACOPY(0, 0, INPUT_SIZE)
        + warming_code
        + store_metered_recovery(
            storage,
            fork,
            output_word,
            gas_consumed=(
                fork.ecrecover_gas(recovered=True, address_warm=address_warm)
                if call_succeeds
                else call_gas
            ),
            label="recovery",
            success=call_succeeds,
            call_opcode=call_opcode,
            gas=call_gas,
        ),
        storage=storage.canary(),
    )

    tx = Transaction(
        to=caller,
        data=signed_input(signer),
        access_list=access_list,
        sender=pre.fund_eoa(),
    )

    state_test(pre=pre, post={caller: Account(storage=storage)}, tx=tx)


@signer_code_cases
@warmed_by_cases
@pytest.mark.with_all_call_opcodes
def test_legacy_fixed_gas(
    state_test: StateTestFiller,
    pre: Alloc,
    call_opcode: Op,
    warmed_by: str | None,
    signer_code: str,
) -> None:
    """
    Test that a caller forwarding the flat fee ecrecover charged before the
    restriction recovers a warm signer, and runs out of gas on a cold one.
    """
    signer = fund_signer_as(pre, signer_code)
    call_succeeds = warmed_by is not None
    warming_code, access_list = warm_signer(warmed_by, signer)
    if call_succeeds and signer_code != "contract":
        output_word = int.from_bytes(signer)
    else:
        output_word = SENTINEL

    storage = Storage()
    caller = pre.deploy_contract(
        Op.CALLDATACOPY(0, 0, INPUT_SIZE)
        + warming_code
        + Op.MSTORE(OUTPUT_OFFSET, SENTINEL)
        + Op.SSTORE(
            storage.store_next(int(call_succeeds), "success"),
            recover(call_opcode, gas=LEGACY_FIXED_GAS),
        )
        + Op.SSTORE(
            storage.store_next(output_word, "output"),
            Op.MLOAD(OUTPUT_OFFSET),
        ),
        storage=storage.canary(),
    )

    tx = Transaction(
        to=caller,
        data=signed_input(signer),
        access_list=access_list,
        sender=pre.fund_eoa(),
    )

    state_test(pre=pre, post={caller: Account(storage=storage)}, tx=tx)


@pytest.mark.parametrize(
    "gas_delta,call_succeeds",
    [
        pytest.param(1, True, id="one-spare"),
        pytest.param(0, True, id="exact"),
        pytest.param(-1, False, id="minus-one"),
    ],
)
@pytest.mark.parametrize(
    "input_size,recovered",
    [
        # Missing input reads as zeros: no `v`, then no `r`, then no `s`.
        pytest.param(0, False, id="empty"),
        pytest.param(64, False, id="hash-and-v"),
        pytest.param(96, False, id="no-s"),
        # A signature ending in a zero byte recovers one byte short.
        pytest.param(INPUT_SIZE - 1, True, id="padded-signature"),
        # Input past the fourth word is ignored.
        pytest.param(INPUT_SIZE + 32, True, id="trailing-word"),
    ],
)
@pytest.mark.with_all_call_opcodes
def test_input_length_gas_boundary(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    call_opcode: Op,
    input_size: int,
    recovered: bool,
    gas_delta: int,
    call_succeeds: bool,
) -> None:
    """
    Test that the length of the input does not change the price: an input
    cut short of a signature pays the base fee alone, and an input that
    recovers a signer pays for the access to it, whether the input is
    shorter or longer than a signature.
    """
    signer = pre.fund_eoa()
    price = fork.ecrecover_gas(recovered=recovered, address_warm=False)
    call_gas = price + gas_delta
    if call_succeeds and recovered:
        output_word = int.from_bytes(signer)
    else:
        output_word = SENTINEL

    # The longest input reads past the signature into the output word,
    # which holds the sentinel by then.
    storage = Storage()
    caller = pre.deploy_contract(
        Op.CALLDATACOPY(0, 0, Op.CALLDATASIZE)
        + store_metered_recovery(
            storage,
            fork,
            output_word,
            gas_consumed=price if call_succeeds else call_gas,
            label="recovery",
            success=call_succeeds,
            call_opcode=call_opcode,
            gas=call_gas,
            args_size=input_size,
        ),
        storage=storage.canary(),
    )

    # The caller's memory holds the whole signature, so only the input
    # size of the call cuts it short.
    tx = Transaction(
        to=caller,
        data=signed_input_ending_in_zero(signer),
        sender=pre.fund_eoa(),
    )

    state_test(pre=pre, post={caller: Account(storage=storage)}, tx=tx)


@pytest.mark.parametrize(
    "gas_delta,call_succeeds",
    [
        pytest.param(1, True, id="one-spare"),
        pytest.param(0, True, id="exact"),
        pytest.param(-1, False, id="minus-one"),
    ],
)
@pytest.mark.parametrize(
    "v,r,s",
    [
        # A `v` other than 27 or 28 fails before any recovery, although
        # this `r` would recover a key under recovery id 2 or 3.
        pytest.param(29, 2, 1, id="v-29"),
        pytest.param(30, 2, 1, id="v-30"),
        pytest.param(0, 1, 1, id="v-0"),
        pytest.param(26, 1, 1, id="v-26"),
        # The whole word is `v`, not its low byte.
        pytest.param(27 + 2**8, 1, 1, id="v-27-high-bit"),
        # So do an `r` or `s` outside [1, secp256k1n), at either end.
        pytest.param(27, 0, 1, id="zero-r"),
        pytest.param(27, SECP256K1N, 1, id="r-at-group-order"),
        pytest.param(27, 2**256 - 1, 1, id="r-max"),
        pytest.param(27, 1, 0, id="zero-s"),
        pytest.param(27, 1, SECP256K1N, id="s-at-group-order"),
        pytest.param(27, 1, 2**256 - 1, id="s-max"),
        # In-range parameters that recover no key: 5 is not the x-coordinate
        # of any curve point, as 5**3 + 7 is a quadratic non-residue.
        pytest.param(27, 5, 1, id="r-not-on-curve"),
        # A recovery that passes every check and yields the point at
        # infinity: `R` is the negated generator and `s` the negated hash,
        # so the two terms cancel.
        pytest.param(
            28,
            SECP256K1_GX,
            -int.from_bytes(DIGEST) % SECP256K1N,
            id="point-at-infinity",
        ),
    ],
)
@pytest.mark.with_all_call_opcodes
def test_failed_recovery_gas_boundary(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    call_opcode: Op,
    v: int,
    r: int,
    s: int,
    gas_delta: int,
    call_succeeds: bool,
) -> None:
    """
    Test that a failed recovery pays the base fee before it fails: the base
    fee or more returns empty output and spends only the base fee, and one
    less runs out of gas.
    """
    base_gas = fork.ecrecover_gas(recovered=False, address_warm=False)
    call_gas = base_gas + gas_delta

    storage = Storage()
    caller = pre.deploy_contract(
        Op.CALLDATACOPY(0, 0, INPUT_SIZE)
        + store_metered_recovery(
            storage,
            fork,
            SENTINEL,
            gas_consumed=base_gas if call_succeeds else call_gas,
            label="recovery",
            success=call_succeeds,
            call_opcode=call_opcode,
            gas=call_gas,
        )
        + Op.SSTORE(
            storage.store_next(0, "returndatasize"), Op.RETURNDATASIZE
        ),
        storage=storage.canary(),
    )

    tx = Transaction(
        to=caller,
        data=EcrecoverInput(msg_hash=int.from_bytes(DIGEST), v=v, r=r, s=s),
        sender=pre.fund_eoa(),
    )

    state_test(pre=pre, post={caller: Account(storage=storage)}, tx=tx)


@pytest.mark.parametrize(
    "priced_as_recovered,gas_delta,call_succeeds",
    [
        pytest.param(True, 0, True, id="exact"),
        pytest.param(True, -1, False, id="access-minus-one"),
        pytest.param(False, -1, False, id="base-minus-one"),
    ],
)
@pytest.mark.parametrize(
    "signer_has_code",
    [
        pytest.param(False, id="balance-only"),
        pytest.param(True, id="contract", marks=pytest.mark.pre_alloc_mutable),
    ],
)
@pytest.mark.with_all_call_opcodes
def test_cold_signer_warmed_only_when_access_paid(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    call_opcode: Op,
    signer_has_code: bool,
    priced_as_recovered: bool,
    gas_delta: int,
    call_succeeds: bool,
) -> None:
    """
    Test that ecrecover warms a cold signer when the call pays for the
    access, whether the address is then returned or withheld, and leaves it
    cold when the call runs out of gas.
    """
    signer = fund_signer(pre, has_code=signer_has_code)
    call_gas = (
        fork.ecrecover_gas(recovered=priced_as_recovered, address_warm=False)
        + gas_delta
    )

    # A failed frame drops whatever it warmed, so only the call that pays
    # for the access leaves the signer warm.
    balance = Op.BALANCE(signer)
    storage = Storage()
    caller = pre.deploy_contract(
        Op.CALLDATACOPY(0, 0, INPUT_SIZE)
        + Op.SSTORE(
            storage.store_next(int(call_succeeds), "success"),
            recover(call_opcode, gas=call_gas),
        )
        + CodeGasMeasure(
            code=balance,
            overhead_cost=balance.gas_cost(fork)
            - Op.BALANCE.with_metadata(address_warm=False).gas_cost(fork),
            extra_stack_items=1,
            sstore_key=storage.store_next(
                Op.BALANCE.with_metadata(address_warm=call_succeeds).gas_cost(
                    fork
                ),
                "balance_gas",
            ),
        ),
        storage=storage.canary(),
    )

    tx = Transaction(
        to=caller, data=signed_input(signer), sender=pre.fund_eoa()
    )

    state_test(pre=pre, post={caller: Account(storage=storage)}, tx=tx)


@pytest.mark.with_all_call_opcodes
def test_access_oog_preserves_prior_warmth(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    call_opcode: Op,
) -> None:
    """
    Test that a signer warmed by the access list is still warm after an
    ecrecover call runs out of gas for the access.
    """
    signer = pre.fund_eoa()

    balance = Op.BALANCE(signer)
    warm_balance = Op.BALANCE.with_metadata(address_warm=True)
    storage = Storage()
    caller = pre.deploy_contract(
        Op.CALLDATACOPY(0, 0, INPUT_SIZE)
        + Op.SSTORE(
            storage.store_next(0, "success"),
            recover(
                call_opcode,
                gas=fork.ecrecover_gas(recovered=True, address_warm=True) - 1,
            ),
        )
        # A failed frame drops only what it added; the caller's warm set
        # is left as it was.
        + CodeGasMeasure(
            code=balance,
            overhead_cost=balance.gas_cost(fork)
            - Op.BALANCE.with_metadata(address_warm=False).gas_cost(fork),
            extra_stack_items=1,
            sstore_key=storage.store_next(
                warm_balance.gas_cost(fork), "balance_gas"
            ),
        ),
        storage=storage.canary(),
    )

    tx = Transaction(
        to=caller,
        data=signed_input(signer),
        access_list=[AccessList(address=signer, storage_keys=[])],
        sender=pre.fund_eoa(),
    )

    state_test(pre=pre, post={caller: Account(storage=storage)}, tx=tx)


def test_repeated_recovery(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
    fork: Fork,
) -> None:
    """
    Test that recovering a signer again in the same transaction costs the
    warm price, and that the signer is cold again in the next transaction
    of the block.

    The input is identical every time, so an implementation that caches the
    precompile result by input must still price each call by warmth.
    """
    signer = pre.fund_eoa()
    cold_gas = fork.ecrecover_gas(recovered=True, address_warm=False)
    warm_gas = fork.ecrecover_gas(recovered=True, address_warm=True)

    first_storage = Storage()
    first_caller = pre.deploy_contract(
        Op.CALLDATACOPY(0, 0, INPUT_SIZE)
        + Op.SSTORE(
            first_storage.store_next(1, "cold_call"), recover(gas=cold_gas)
        )
        + Op.SSTORE(
            first_storage.store_next(1, "warm_call"), recover(gas=warm_gas)
        )
        + Op.SSTORE(
            first_storage.store_next(signer, "output"),
            Op.MLOAD(OUTPUT_OFFSET),
        ),
        storage=first_storage.canary(),
    )

    # The warm price runs out of gas before the cold call warms the signer.
    second_storage = Storage()
    second_caller = pre.deploy_contract(
        Op.CALLDATACOPY(0, 0, INPUT_SIZE)
        + Op.SSTORE(
            second_storage.store_next(0, "warm_call"), recover(gas=warm_gas)
        )
        + Op.SSTORE(
            second_storage.store_next(1, "cold_call"), recover(gas=cold_gas)
        )
        + Op.SSTORE(
            second_storage.store_next(signer, "output"),
            Op.MLOAD(OUTPUT_OFFSET),
        ),
        storage=second_storage.canary(),
    )

    data = signed_input(signer)
    sender = pre.fund_eoa()
    blockchain_test(
        pre=pre,
        blocks=[
            Block(
                txs=[
                    Transaction(to=first_caller, data=data, sender=sender),
                    Transaction(to=second_caller, data=data, sender=sender),
                ]
            )
        ],
        post={
            first_caller: Account(storage=first_storage),
            second_caller: Account(storage=second_storage),
        },
    )


@pytest.mark.parametrize(
    "recoverer_exit,frame_succeeds",
    [
        pytest.param(Op.STOP, True, id="success"),
        pytest.param(Op.REVERT(0, 0), False, id="revert"),
        pytest.param(Op.INVALID, False, id="invalid"),
    ],
)
@pytest.mark.parametrize(
    "warm_on_entry",
    [
        pytest.param(False, id="cold"),
        pytest.param(True, id="access-list"),
    ],
)
def test_warmth_after_recovering_frame(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    warm_on_entry: bool,
    recoverer_exit: Bytecode,
    frame_succeeds: bool,
) -> None:
    """
    Test that a signer warmed by a recovery stays warm for the caller only
    when the frame that recovered it succeeds, and that a signer already
    warm before that frame stays warm whatever its outcome.

    A revert or an exceptional halt restores the warm set to what it was on
    entry to the frame, so a signer the frame warmed is cold again and the
    warm price runs out of gas. The read itself stays in the block access
    list either way, which also shows the recovery in a failed frame was
    paid.
    """
    signer = pre.fund_eoa()

    recoverer = pre.deploy_contract(
        Op.CALLDATACOPY(0, 0, INPUT_SIZE)
        + Op.POP(
            recover(
                gas=fork.ecrecover_gas(
                    recovered=True, address_warm=warm_on_entry
                ),
                ret_size=0,
            )
        )
        + recoverer_exit
    )

    storage = Storage()
    caller = pre.deploy_contract(
        Op.CALLDATACOPY(0, 0, INPUT_SIZE)
        + Op.SSTORE(
            storage.store_next(int(frame_succeeds), "recoverer_success"),
            Op.CALL(address=recoverer, args_offset=0, args_size=INPUT_SIZE),
        )
        + Op.SSTORE(
            storage.store_next(
                int(frame_succeeds or warm_on_entry), "warm_price_call"
            ),
            recover(gas=fork.ecrecover_gas(recovered=True, address_warm=True)),
        ),
        storage=storage.canary(),
    )

    # An access list warms the signer without reading it.
    tx = Transaction(
        to=caller,
        data=signed_input(signer),
        access_list=(
            [AccessList(address=signer, storage_keys=[])]
            if warm_on_entry
            else None
        ),
        sender=pre.fund_eoa(),
    )

    state_test(
        pre=pre,
        post={caller: Account(storage=storage)},
        tx=tx,
        expected_block_access_list=BlockAccessListExpectation(
            account_expectations={signer: BalAccountExpectation.empty()}
        ),
    )


@pytest.mark.parametrize(
    "warmed_as",
    [
        pytest.param("sender", id="sender"),
        pytest.param(
            "coinbase",
            id="coinbase",
            marks=pytest.mark.execute(
                pytest.mark.skip(
                    reason="requires env.fee_recipient as block coinbase"
                )
            ),
        ),
        pytest.param("executing-account", id="executing-account"),
    ],
)
def test_signer_warmed_by_transaction(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    warmed_as: str,
) -> None:
    """
    Test that a signer the transaction has already warmed is recovered for
    the warm price: the sender, the block coinbase, and a delegated account
    recovering its own signature.
    """
    # The signer, and so the expected output, depends on the case, so the
    # output slot is filled in once the signer exists.
    storage = Storage()
    success_slot = storage.store_next(1, "success")
    output_slot = storage.store_next(0, "output")
    recovering_code = (
        Op.CALLDATACOPY(0, 0, INPUT_SIZE)
        + Op.MSTORE(OUTPUT_OFFSET, SENTINEL)
        + Op.SSTORE(
            success_slot,
            recover(gas=fork.ecrecover_gas(recovered=True, address_warm=True)),
        )
        + Op.SSTORE(output_slot, Op.MLOAD(OUTPUT_OFFSET))
    )

    # Each case warms the signer a different way, so each builds its own
    # transaction shape.
    env = Environment()
    if warmed_as == "sender":
        signer = pre.fund_eoa()
        sender = signer
        to = pre.deploy_contract(recovering_code)
        storage_owner = to
    elif warmed_as == "coinbase":
        signer = pre.fund_eoa()
        sender = pre.fund_eoa()
        to = pre.deploy_contract(recovering_code)
        storage_owner = to
        env = Environment(fee_recipient=signer)
    elif warmed_as == "executing-account":
        # The delegation designation keeps the signer's address returned,
        # and the code runs as the signer, the call target.
        signer = pre.fund_eoa(delegation=pre.deploy_contract(recovering_code))
        sender = pre.fund_eoa()
        to = signer
        storage_owner = signer
    else:
        raise ValueError(f"unknown warmed_as: {warmed_as}")
    storage[output_slot] = signer

    tx = Transaction(to=to, data=signed_input(signer), sender=sender)

    state_test(
        env=env,
        pre=pre,
        post={storage_owner: Account(storage=storage)},
        tx=tx,
    )


@pytest.mark.parametrize(
    "recoverer_exit,frame_succeeds",
    [
        pytest.param(Op.RETURN(0, 32), True, id="success"),
        pytest.param(Op.REVERT(0, 32), False, id="revert"),
    ],
)
@pytest.mark.parametrize(
    "make_signer",
    [
        # A signer with no account is read as an account with empty code.
        pytest.param(lambda pre: pre.fund_eoa(amount=0), id="absent"),
        pytest.param(lambda pre: pre.fund_eoa(), id="balance-only"),
        pytest.param(
            lambda pre: pre.fund_eoa(code=CONTRACT_CODE),
            id="contract",
            marks=pytest.mark.pre_alloc_mutable,
        ),
    ],
)
def test_bal_records_recovered_signer(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    make_signer: Callable[[Alloc], EOA],
    recoverer_exit: Bytecode,
    frame_succeeds: bool,
) -> None:
    """
    Test that a recovery puts the signer in the block access list, whether
    the address is returned or withheld, and keeps it there when the caller
    reverts.
    """
    signer = make_signer(pre)

    # The recoverer hands the precompile call's result back either way.
    recoverer = pre.deploy_contract(
        Op.CALLDATACOPY(0, 0, INPUT_SIZE)
        + Op.MSTORE(
            0,
            recover(
                gas=fork.ecrecover_gas(recovered=True, address_warm=False)
            ),
        )
        + recoverer_exit
    )

    storage = Storage()
    caller = pre.deploy_contract(
        Op.CALLDATACOPY(0, 0, INPUT_SIZE)
        + Op.SSTORE(
            storage.store_next(int(frame_succeeds), "recoverer_success"),
            Op.CALL(address=recoverer, args_offset=0, args_size=INPUT_SIZE),
        )
        + Op.RETURNDATACOPY(0, 0, 32)
        + Op.SSTORE(storage.store_next(1, "success"), Op.MLOAD(0)),
        storage=storage.canary(),
    )

    tx = Transaction(
        to=caller, data=signed_input(signer), sender=pre.fund_eoa()
    )

    # The read is recorded when the access is paid for, and a revert does
    # not remove it.
    state_test(
        pre=pre,
        post={caller: Account(storage=storage)},
        tx=tx,
        expected_block_access_list=BlockAccessListExpectation(
            account_expectations={signer: BalAccountExpectation.empty()}
        ),
    )


@pytest.mark.parametrize(
    "priced_as_recovered",
    [
        pytest.param(True, id="access-minus-one"),
        pytest.param(False, id="base-minus-one"),
    ],
)
@pytest.mark.parametrize(
    "access_listed,read_first",
    [
        pytest.param(False, False, id="cold"),
        pytest.param(True, False, id="access-list"),
        pytest.param(False, True, id="balance"),
    ],
)
def test_bal_after_oog(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    access_listed: bool,
    read_first: bool,
    priced_as_recovered: bool,
) -> None:
    """
    Test that an ecrecover call that runs out of gas does not read the
    signer, which reaches the block access list only through another read.
    """
    signer = pre.fund_eoa()
    call_gas = (
        fork.ecrecover_gas(
            recovered=priced_as_recovered,
            address_warm=access_listed or read_first,
        )
        - 1
    )

    # Only the BALANCE case reads the signer outside ecrecover; access list
    # entries are not added to the block access list by themselves.
    storage = Storage()
    caller = pre.deploy_contract(
        (Op.POP(Op.BALANCE(signer)) if read_first else Bytecode())
        + Op.CALLDATACOPY(0, 0, INPUT_SIZE)
        + Op.MSTORE(OUTPUT_OFFSET, SENTINEL)
        + Op.SSTORE(storage.store_next(0, "success"), recover(gas=call_gas))
        + Op.SSTORE(
            storage.store_next(SENTINEL, "output"), Op.MLOAD(OUTPUT_OFFSET)
        ),
        storage=storage.canary(),
    )

    tx = Transaction(
        to=caller,
        data=signed_input(signer),
        access_list=(
            [AccessList(address=signer, storage_keys=[])]
            if access_listed
            else None
        ),
        sender=pre.fund_eoa(),
    )

    state_test(
        pre=pre,
        post={caller: Account(storage=storage)},
        tx=tx,
        expected_block_access_list=BlockAccessListExpectation(
            account_expectations={
                signer: BalAccountExpectation.empty() if read_first else None
            }
        ),
    )


@pytest.mark.parametrize(
    "outcome",
    [
        pytest.param("failed", id="failed"),
        pytest.param("cold", id="cold"),
        pytest.param("access-list", id="access-list"),
        pytest.param("balance", id="balance"),
        pytest.param("ecrecover", id="prior-recovery"),
    ],
)
@pytest.mark.filter_combinations(
    lambda outcome, signer_code, **_: (
        outcome != "failed" or signer_code == "balance-only"
    ),
    reason="invalid v returns before the signer code is read",
)
@signer_code_cases
@pytest.mark.with_all_call_opcodes
def test_gas_charged_to_caller(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    call_opcode: Op,
    signer_code: str,
    outcome: str,
) -> None:
    """
    Test what a caller that forwards all of its gas pays and gets back:
    the base fee for a failed recovery, and the access and the code read
    on top for a recovery, returned or withheld.
    """
    signer = fund_signer_as(pre, signer_code)
    output_word: int = SENTINEL
    if signer_code != "contract" and outcome != "failed":
        output_word = int.from_bytes(signer)
    if outcome == "failed":
        warming_code, access_list = warm_signer("access-list", signer)
        # A warm signer does not make a failed recovery pay for an access.
        data = signed_input(signer, v=29)
        expected_gas = fork.ecrecover_gas(recovered=False, address_warm=True)
    elif outcome == "cold":
        warming_code, access_list = warm_signer(None, signer)
        data = signed_input(signer)
        expected_gas = fork.ecrecover_gas(recovered=True, address_warm=False)
    elif outcome in ("access-list", "balance", "ecrecover"):
        warming_code, access_list = warm_signer(outcome, signer)
        data = signed_input(signer)
        expected_gas = fork.ecrecover_gas(recovered=True, address_warm=True)
    else:
        raise ValueError(f"unknown outcome: {outcome}")

    storage = Storage()
    caller = pre.deploy_contract(
        Op.CALLDATACOPY(0, 0, INPUT_SIZE)
        + warming_code
        + store_metered_recovery(
            storage,
            fork,
            output_word,
            gas_consumed=expected_gas,
            label="recovery",
            success=True,
            call_opcode=call_opcode,
            gas=Op.GAS,
        ),
        storage=storage.canary(),
    )

    tx = Transaction(
        to=caller, data=data, access_list=access_list, sender=pre.fund_eoa()
    )

    state_test(pre=pre, post={caller: Account(storage=storage)}, tx=tx)


@pytest.mark.parametrize(
    "gas_limit_delta,status",
    [
        # A spare gas tells the amount billed from a burnt gas limit.
        pytest.param(1, 1, id="one-spare"),
        pytest.param(0, 1, id="exact"),
        pytest.param(-1, 0, id="minus-one"),
    ],
)
@pytest.mark.parametrize(
    "case",
    [
        pytest.param("empty-input", id="empty-input"),
        pytest.param("failed", id="failed"),
        pytest.param("cold", id="cold"),
        pytest.param("access-list", id="access-list"),
        pytest.param("sender", id="sender"),
    ],
)
def test_transaction_to_ecrecover_gas_used(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    case: str,
    gas_limit_delta: int,
    status: int,
) -> None:
    """
    Test that a transaction sent to ecrecover uses its intrinsic gas plus
    what the precompile charges, and fails with one gas less.
    """
    signer = pre.fund_eoa()
    sender = signer if case == "sender" else pre.fund_eoa()

    # The storage keys lift the standard intrinsic cost above the calldata
    # floor, which would otherwise hide what the precompile charges. They
    # sit under the signer only where the case warms it.
    storage_keys = [1, 2, 3]
    listed = signer if case == "access-list" else pre.fund_eoa(amount=0)
    access_list: list[AccessList] | None = [
        AccessList(address=listed, storage_keys=storage_keys)
    ]

    if case == "empty-input":
        # No calldata has no floor to lift.
        data = b""
        access_list = None
        ecrecover_gas = fork.ecrecover_gas(recovered=False, address_warm=False)
    elif case == "failed":
        data = bytes(signed_input(signer, v=29))
        ecrecover_gas = fork.ecrecover_gas(recovered=False, address_warm=False)
    elif case == "cold":
        data = bytes(signed_input(signer))
        ecrecover_gas = fork.ecrecover_gas(recovered=True, address_warm=False)
    elif case in ("access-list", "sender"):
        data = bytes(signed_input(signer))
        ecrecover_gas = fork.ecrecover_gas(recovered=True, address_warm=True)
    else:
        raise ValueError(f"unknown case: {case}")

    standard_cost = fork.transaction_intrinsic_cost_calculator()(
        calldata=data,
        access_list=access_list,
        return_cost_deducted_prior_execution=True,
    )
    floor_cost = fork.transaction_data_floor_cost_calculator()(
        data=data, access_list=access_list
    )
    assert standard_cost + ecrecover_gas > floor_cost, (
        "the floor hides the precompile's gas"
    )

    # Out of gas, the transaction uses all of its gas limit.
    gas_limit = standard_cost + ecrecover_gas + gas_limit_delta
    gas_used = standard_cost + ecrecover_gas if status else gas_limit
    tx = Transaction(
        to=Spec.ECRECOVER,
        data=data,
        access_list=access_list,
        gas_limit=gas_limit,
        sender=sender,
        expected_receipt=TransactionReceipt(
            status=status, cumulative_gas_used=gas_used
        ),
    )

    state_test(pre=pre, post={}, tx=tx)


@pytest.mark.parametrize(
    "gas_limit_delta",
    [
        pytest.param(0, id="exact"),
        pytest.param(-1, id="minus-one", marks=pytest.mark.exception_test),
    ],
)
def test_authorization_recovery_gas(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    gas_limit_delta: int,
) -> None:
    """
    Test that the lower base fee of the precompile leaves the signature
    recovery priced into an authorization as it was: a transaction with one
    authorization is valid with exactly its intrinsic gas and invalid with
    one less.
    """
    sender = pre.fund_eoa()
    authority = pre.fund_eoa()
    authorization_list = [
        AuthorizationTuple(
            address=pre.deploy_contract(Op.STOP), nonce=0, signer=authority
        )
    ]

    standard_cost = fork.transaction_intrinsic_cost_calculator()(
        authorization_list_or_count=authorization_list,
        return_cost_deducted_prior_execution=True,
    )
    floor_cost = fork.transaction_data_floor_cost_calculator()(data=b"")
    assert standard_cost > floor_cost, (
        "the calldata floor hides the authorization's gas"
    )

    valid = gas_limit_delta >= 0
    tx = Transaction(
        to=pre.fund_eoa(amount=0),
        gas_limit=standard_cost + gas_limit_delta,
        authorization_list=authorization_list,
        sender=sender,
        error=None if valid else TransactionException.INTRINSIC_GAS_TOO_LOW,
    )

    # The intrinsic gas leaves none for what applying the authorization
    # charges, so the included transaction leaves the authority as it was.
    state_test(
        pre=pre,
        post={
            sender: Account(nonce=1 if valid else 0),
            authority: Account(nonce=0, code=b""),
        },
        tx=tx,
    )
