"""
Tests of `SETSELFDELEGATE` and the ECDSA-disabled delegation of
[EIP-7851: Code-Controlled EOA Delegation](https://eips.ethereum.org/EIPS/eip-7851).
"""

import pytest
from execution_testing import (
    EOA,
    AccessList,
    Account,
    Address,
    Alloc,
    AuthorizationTuple,
    BalAccountExpectation,
    BalCodeChange,
    Block,
    BlockAccessListExpectation,
    BlockchainTestFiller,
    Bytecode,
    Bytes,
    ChainConfig,
    CodeGasMeasure,
    Conditional,
    Fork,
    Frame,
    FrameFlag,
    Hash,
    Header,
    Op,
    RecipientType,
    StateTestFiller,
    Storage,
    Transaction,
    TransactionException,
    TransactionReceipt,
    compute_create_address,
)

from .spec import Spec, ref_spec_7851

REFERENCE_SPEC_GIT_PATH = ref_spec_7851.git_path
REFERENCE_SPEC_VERSION = ref_spec_7851.version

pytestmark = pytest.mark.valid_from("EIP7851")

WALLET = Op.SSTORE(1, Op.SETSELFDELEGATE(Op.CALLDATALOAD(0))) + Op.STOP
"""Delegate code that stores the result of the instruction in slot 1."""


PROBE = Op.SETSELFDELEGATE(Op.CALLDATALOAD(0)) + Op.STOP
"""Code that only runs the instruction, so a failed call means it halted."""

ENDINGS = {"stop": Op.STOP, "revert": Op.REVERT(0, 0), "halt": Op.INVALID}
"""How a frame that ran the instruction ends."""


def disable_ecdsa(
    sender: EOA, account: Address, delegate: Address
) -> Transaction:
    """
    Return a transaction calling `account`, whose delegate code runs the
    instruction with `delegate`.
    """
    return Transaction(
        sender=sender,
        to=account,
        data=Hash(delegate, left_padding=True),
        gas_limit=500_000,
    )


@pytest.mark.parametrize("high_bits", [b"", b"\xff" * 12])
def test_disables_ecdsa_and_defers_the_write(
    state_test: StateTestFiller, pre: Alloc, high_bits: bytes
) -> None:
    """
    Write `0xef0101 || delegate` when the transaction ends: a read of the
    account's code later in the same transaction sees the old indicator.
    Bits above the address in the stack item are ignored.
    """
    wallet = pre.deploy_contract(code=WALLET)
    new_delegate = pre.deploy_contract(code=Op.STOP)
    account = pre.fund_eoa(delegation=wallet)
    old_indicator = Spec.ECDSA_ENABLED + wallet
    storage = Storage()
    caller = pre.deploy_contract(
        code=Op.MSTORE(0, Op.CALLDATALOAD(0))
        + Op.SSTORE(
            storage.store_next(1), Op.CALL(address=account, args_size=32)
        )
        + Op.SSTORE(
            storage.store_next(Bytes(old_indicator).keccak256()),
            Op.EXTCODEHASH(account),
        )
        + Op.SSTORE(
            storage.store_next(len(old_indicator)), Op.EXTCODESIZE(account)
        )
        + Op.EXTCODECOPY(account, 0, 0, 32)
        + Op.SSTORE(
            storage.store_next(Hash(old_indicator, right_padding=True)),
            Op.MLOAD(0),
        )
    )
    tx = Transaction(
        sender=pre.fund_eoa(),
        to=caller,
        data=Hash(high_bits + new_delegate, left_padding=True),
        gas_limit=1_000_000,
    )
    state_test(
        pre=pre,
        tx=tx,
        post={
            caller: Account(storage=storage),
            account: Account(
                code=Spec.ECDSA_DISABLED + new_delegate, storage={1: 1}
            ),
        },
    )


@pytest.mark.parametrize("high_bits", [b"", b"\xff" * 12])
def test_zero_address_changes_nothing(
    state_test: StateTestFiller, pre: Alloc, high_bits: bytes
) -> None:
    """
    Push `0` and leave the delegation alone for the zero address, whatever
    the bits above it in the stack item.
    """
    wallet = pre.deploy_contract(code=WALLET)
    start = Storage({1: 5})  # type: ignore[dict-item]
    account = pre.fund_eoa(delegation=wallet, storage=start)
    tx = Transaction(
        sender=pre.fund_eoa(),
        to=account,
        data=Hash(high_bits + bytes(20), left_padding=True),
        gas_limit=200_000,
    )
    state_test(
        pre=pre,
        tx=tx,
        post={
            account: Account(code=Spec.ECDSA_ENABLED + wallet, storage={1: 0}),
        },
    )


def call_that_halts(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    call: Op,
    target: Address,
    target_code: Bytecode | bytes,
    delegate: str,
    target_delegated: bool,
) -> None:
    """
    Fill a test in which `call` to `target` runs the instruction and halts,
    which costs the call all the gas it was given and leaves `target_code`
    in the account.
    """
    given = 100_000
    measured = call(
        gas=given,
        address=target,
        args_size=32,
        address_warm=False,
        delegated_address=target_delegated,
        delegated_address_warm=False,
    )
    storage = Storage()
    caller = pre.deploy_contract(
        code=Op.MSTORE(0, Op.CALLDATALOAD(0))
        + CodeGasMeasure(
            code=measured,
            extra_stack_items=1,
            sstore_key=storage.store_next(
                measured.gas_cost(fork) + given, "gas the call costs"
            ),
        )
        + Op.SSTORE(
            storage.store_next(0, "call fails"),
            call(gas=given, address=target, args_size=32),
        )
        + Op.SSTORE(storage.store_next(1, "reached"), 1)
    )
    if delegate == "a_contract":
        argument = pre.deploy_contract(code=Op.STOP)
    elif delegate == "zero_address":
        argument = Address(0)
    else:
        raise ValueError(delegate)
    tx = Transaction(
        sender=pre.fund_eoa(),
        to=caller,
        data=Hash(argument, left_padding=True),
        gas_limit=500_000,
    )
    state_test(
        pre=pre,
        tx=tx,
        post={
            caller: Account(storage=storage),
            target: Account(code=target_code),
        },
    )


# A static call halts for its context too, in a test of its own.
@pytest.mark.with_all_call_opcodes(
    selector=lambda call_opcode: call_opcode != Op.STATICCALL
)
@pytest.mark.parametrize("delegate", ["a_contract", "zero_address"])
def test_halts_without_a_delegation(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    call_opcode: Op,
    delegate: str,
) -> None:
    """
    Halt in regular code, where the account running it holds no
    delegation, also for the zero address.
    """
    probe = pre.deploy_contract(code=PROBE)
    call_that_halts(
        state_test, pre, fork, call_opcode, probe, PROBE, delegate, False
    )


@pytest.mark.parametrize("delegate", ["a_contract", "zero_address"])
def test_halts_in_a_static_call(
    state_test: StateTestFiller, pre: Alloc, fork: Fork, delegate: str
) -> None:
    """
    Halt in a static call of a delegated account, also for the zero
    address.
    """
    probe = pre.deploy_contract(code=PROBE)
    account = pre.fund_eoa(delegation=probe)
    indicator = Spec.ECDSA_ENABLED + probe
    call_that_halts(
        state_test,
        pre,
        fork,
        Op.STATICCALL,
        account,
        indicator,
        delegate,
        True,
    )


def test_halts_on_an_empty_stack(
    state_test: StateTestFiller, pre: Alloc, fork: Fork
) -> None:
    """Halt in a delegated account when the stack holds no argument."""
    wallet = pre.deploy_contract(code=Op.SETSELFDELEGATE + Op.STOP)
    account = pre.fund_eoa(delegation=wallet)
    indicator = Spec.ECDSA_ENABLED + wallet
    call_that_halts(
        state_test, pre, fork, Op.CALL, account, indicator, "a_contract", True
    )


@pytest.mark.parametrize("ending", ["stop", "revert", "halt"])
@pytest.mark.parametrize("frame", ["sub_call", "transaction"])
def test_failed_frame_drops_the_pending_delegation(
    state_test: StateTestFiller, pre: Alloc, frame: str, ending: str
) -> None:
    """
    Keep the old delegation when the frame that ran the instruction
    reverts or halts, a sub-call the transaction survives or the
    transaction's own frame. The same frame ending with `STOP` writes it.
    """
    wallet = pre.deploy_contract(
        code=Op.POP(Op.SETSELFDELEGATE(Op.CALLDATALOAD(0))) + ENDINGS[ending]
    )
    new_delegate = pre.deploy_contract(code=Op.STOP)
    account = pre.fund_eoa(delegation=wallet)
    post = {}
    if frame == "sub_call":
        storage = Storage()
        caller = pre.deploy_contract(
            code=Op.MSTORE(0, Op.CALLDATALOAD(0))
            + Op.SSTORE(
                storage.store_next(int(ending == "stop"), "call succeeds"),
                # Not all the gas: a halt burns what the call was given.
                Op.CALL(gas=100_000, address=account, args_size=32),
            )
            + Op.SSTORE(storage.store_next(1, "reached"), 1)
        )
        to = caller
        post[caller] = Account(storage=storage)
    elif frame == "transaction":
        to = account
    else:
        raise ValueError(frame)
    tx = Transaction(
        sender=pre.fund_eoa(),
        to=to,
        data=Hash(new_delegate, left_padding=True),
        gas_limit=500_000,
    )
    if ending == "stop":
        post[account] = Account(code=Spec.ECDSA_DISABLED + new_delegate)
    else:
        post[account] = Account(code=Spec.ECDSA_ENABLED + wallet)
    state_test(pre=pre, tx=tx, post=post)


@pytest.mark.parametrize("ending", ["stop", "revert", "halt"])
@pytest.mark.parametrize("mode", ["sender", "default"])
def test_each_frame_writes_its_pending_delegation(
    state_test: StateTestFiller, pre: Alloc, mode: str, ending: str
) -> None:
    """
    Write the indicator when the frame of a frame transaction that ran
    the instruction ends, so the next frame sees it, and drop it when that
    frame reverts or halts.
    """
    wallet = pre.deploy_contract(
        code=Op.POP(Op.SETSELFDELEGATE(Op.CALLDATALOAD(0))) + ENDINGS[ending]
    )
    new_delegate = pre.deploy_contract(code=Op.STOP)
    account = pre.fund_eoa(delegation=wallet)
    relayer = pre.fund_eoa()
    observer = pre.deploy_contract(code=Op.SSTORE(0, Op.EXTCODEHASH(account)))
    budget = {"gas_limit": 200_000, "state_gas_limit": 200_000}
    if mode == "sender":
        first = Frame.sender(
            target=account,
            data=Hash(new_delegate, left_padding=True),
            **budget,
        )
    elif mode == "default":
        first = Frame.default(
            target=account,
            data=Hash(new_delegate, left_padding=True),
            **budget,
        )
    else:
        raise ValueError(mode)
    tx = Transaction(
        sender=relayer,
        frames=[
            Frame.proof(relayer),
            Frame.verify(gas_limit=60_000),
            first,
            Frame.sender(target=observer, **budget),
        ],
    )
    if ending == "stop":
        code = Spec.ECDSA_DISABLED + new_delegate
    else:
        code = Spec.ECDSA_ENABLED + wallet
    state_test(
        pre=pre,
        tx=tx,
        post={
            account: Account(code=code),
            observer: Account(storage={0: Bytes(code).keccak256()}),
        },
    )


@pytest.mark.parametrize(
    "runs_it", [pytest.param(True, marks=pytest.mark.exception_test), False]
)
def test_halts_in_a_verify_frame(
    state_test: StateTestFiller, pre: Alloc, runs_it: bool
) -> None:
    """
    Halt in a `VERIFY` frame, which runs as a static call, so the frame
    transaction of the account is invalid. Without the instruction the
    same frame approves.
    """
    new_delegate = pre.deploy_contract(code=Op.STOP)
    approve = Op.APPROVE(
        0, 0, FrameFlag.APPROVE_EXECUTION | FrameFlag.APPROVE_PAYMENT
    )
    if runs_it:
        verify = Op.POP(Op.SETSELFDELEGATE(new_delegate)) + approve
        error = TransactionException.TYPE_6_INVALID_FRAME_EXECUTION
        recorded = 0
    else:
        verify = approve
        error = None
        recorded = 1
    wallet = pre.deploy_contract(code=verify)
    account = pre.fund_eoa(delegation=wallet)
    recorder = pre.deploy_contract(code=Op.SSTORE(0, 1))
    tx = Transaction(
        sender=account,
        frames=[
            Frame.verify(gas_limit=60_000),
            Frame.sender(
                target=recorder, gas_limit=200_000, state_gas_limit=200_000
            ),
        ],
        error=error,
    )
    state_test(
        pre=pre,
        tx=tx,
        post={
            account: Account(code=Spec.ECDSA_ENABLED + wallet),
            recorder: Account(storage={0: recorded}),
        },
    )


def test_a_call_back_into_the_account_runs_the_old_code(
    state_test: StateTestFiller, pre: Alloc
) -> None:
    """
    Run the old delegate's code for a call back into the account after
    the instruction, since the indicator is written only when the
    transaction ends.
    """
    new_delegate = pre.deploy_contract(code=Op.SSTORE(2, 2))
    wallet = pre.deploy_contract(
        code=Conditional(
            condition=Op.ISZERO(Op.CALLDATASIZE),
            if_true=Op.SSTORE(2, 1),
            if_false=Op.SSTORE(1, Op.SETSELFDELEGATE(Op.CALLDATALOAD(0)))
            + Op.SSTORE(3, Op.CALL(gas=Op.GAS, address=Op.ADDRESS)),
        )
    )
    account = pre.fund_eoa(delegation=wallet)
    tx = Transaction(
        sender=pre.fund_eoa(),
        to=account,
        data=Hash(new_delegate, left_padding=True),
        gas_limit=500_000,
    )
    state_test(
        pre=pre,
        tx=tx,
        post={
            account: Account(
                code=Spec.ECDSA_DISABLED + new_delegate,
                storage={1: 1, 2: 1, 3: 1},
            ),
        },
    )


def test_runs_from_a_delegation_set_in_the_same_transaction(
    state_test: StateTestFiller, pre: Alloc
) -> None:
    """
    Disable ECDSA for an account without code that an authorization of
    the same transaction delegates: the instruction reads the account's
    code as it is when the instruction runs.
    """
    wallet = pre.deploy_contract(code=WALLET)
    new_delegate = pre.deploy_contract(code=Op.STOP)
    account = pre.fund_eoa()
    tx = Transaction(
        sender=pre.fund_eoa(),
        to=account,
        data=Hash(new_delegate, left_padding=True),
        gas_limit=500_000,
        authorization_list=[
            AuthorizationTuple(
                address=wallet, nonce=account.nonce, signer=account
            )
        ],
    )
    state_test(
        pre=pre,
        tx=tx,
        post={
            account: Account(
                code=Spec.ECDSA_DISABLED + new_delegate,
                nonce=int(account.nonce) + 1,
                storage={1: 1},
            ),
        },
    )


def batching_wallet(call: Op) -> Bytecode:
    """
    Return delegate code that runs the instruction when called with one
    word, and otherwise runs the code at the address in its first word,
    through `call`, with the second word.
    """
    return Conditional(
        condition=Op.EQ(Op.CALLDATASIZE, 32),
        if_true=Op.SSTORE(1, Op.SETSELFDELEGATE(Op.CALLDATALOAD(0))),
        if_false=Op.MSTORE(0, Op.CALLDATALOAD(32))
        + Op.SSTORE(
            2,
            # Not all the gas: a halt burns what the call was given.
            call(gas=500_000, address=Op.CALLDATALOAD(0), args_size=32),
        )
        + Op.SSTORE(3, 1),
    )


@pytest.mark.parametrize("ecdsa", ["enabled", "disabled"])
@pytest.mark.parametrize(
    "reached",
    [
        "the_delegate",
        "the_account",
        "other_code",
        "other_code_with_the_zero_address",
        "other_code_through_a_module",
    ],
)
@pytest.mark.parametrize("call", [Op.DELEGATECALL, Op.CALLCODE])
def test_any_code_in_the_account_context_runs_the_instruction(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
    call: Op,
    reached: str,
    ecdsa: str,
) -> None:
    """
    Redelegate from any code the account runs through `call`: its
    delegate, itself, other code, or other code one call deeper. The
    instruction acts on the execution-context address, whatever code
    runs there, and pushes `0` with no change for the zero address.
    """
    wallet = pre.deploy_contract(code=batching_wallet(call))
    new_delegate = pre.deploy_contract(code=Op.STOP)
    account = pre.fund_eoa(delegation=wallet)
    redelegates = reached != "other_code_with_the_zero_address"
    argument = new_delegate
    if reached == "the_delegate":
        target = wallet
    elif reached == "the_account":
        target = account
    elif reached == "other_code":
        target = pre.deploy_contract(code=PROBE)
    elif reached == "other_code_with_the_zero_address":
        target = pre.deploy_contract(code=PROBE)
        argument = Address(0)
    else:
        probe = pre.deploy_contract(code=PROBE)
        target = pre.deploy_contract(
            code=Op.MSTORE(0, Op.CALLDATALOAD(0))
            + Conditional(
                condition=call(gas=Op.GAS, address=probe, args_size=32),
                if_true=Op.STOP,
                if_false=Op.REVERT(0, 0),
            )
        )
    relayer = pre.fund_eoa()
    txs = []
    if ecdsa == "enabled":
        marker = Spec.ECDSA_ENABLED
    elif ecdsa == "disabled":
        txs.append(disable_ecdsa(relayer, account, wallet))
        marker = Spec.ECDSA_DISABLED
    else:
        raise ValueError(ecdsa)
    txs.append(
        Transaction(
            sender=relayer,
            to=account,
            data=Hash(target, left_padding=True)
            + Hash(argument, left_padding=True),
            gas_limit=2_000_000,
        )
    )
    # Slot 1 holds the instruction's result where the wallet code ran it.
    slot_1 = 0
    if ecdsa == "disabled" or reached in ("the_delegate", "the_account"):
        slot_1 = 1
    if redelegates:
        code = Spec.ECDSA_DISABLED + new_delegate
    else:
        code = marker + wallet
    after = Account(code=code, storage={1: slot_1, 2: 1, 3: 1})
    blockchain_test(pre=pre, blocks=[Block(txs=txs)], post={account: after})


def test_other_code_runs_it_in_a_frame_transaction(
    state_test: StateTestFiller, pre: Alloc
) -> None:
    """
    Redelegate from other code the account runs through `DELEGATECALL`
    when a frame of a frame transaction calls it, and write the
    indicator when that frame ends.
    """
    wallet = pre.deploy_contract(code=batching_wallet(Op.DELEGATECALL))
    new_delegate = pre.deploy_contract(code=Op.STOP)
    target = pre.deploy_contract(code=PROBE)
    account = pre.fund_eoa(delegation=wallet)
    relayer = pre.fund_eoa()
    tx = Transaction(
        sender=relayer,
        frames=[
            Frame.proof(relayer),
            Frame.verify(gas_limit=60_000),
            Frame.sender(
                target=account,
                data=Hash(target, left_padding=True)
                + Hash(new_delegate, left_padding=True),
                gas_limit=1_500_000,
                state_gas_limit=500_000,
            ),
        ],
    )
    after = Account(
        code=Spec.ECDSA_DISABLED + new_delegate, storage={2: 1, 3: 1}
    )
    state_test(pre=pre, tx=tx, post={account: after})


@pytest.mark.parametrize("already", ["held", "pending"])
def test_the_same_delegate_again_pushes_one(
    blockchain_test: BlockchainTestFiller, pre: Alloc, already: str
) -> None:
    """
    Push `1` for a delegate the account's ECDSA-disabled indicator
    already names, held in its code or pending from earlier in the
    transaction: the instruction records the indicator for any address
    but zero. Each transaction adds the result plus one to slot 1.
    """
    again = Op.SSTORE(
        1,
        Op.ADD(Op.SLOAD(1), Op.ADD(1, Op.SETSELFDELEGATE(Op.CALLDATALOAD(0)))),
    )
    relayer = pre.fund_eoa()
    if already == "held":
        wallet = pre.deploy_contract(code=again)
        account = pre.fund_eoa(delegation=wallet)
        delegate = wallet
        txs = [disable_ecdsa(relayer, account, delegate)]
    elif already == "pending":
        wallet = pre.deploy_contract(
            code=Op.POP(Op.SETSELFDELEGATE(Op.CALLDATALOAD(0))) + again
        )
        account = pre.fund_eoa(delegation=wallet)
        delegate = pre.deploy_contract(code=Op.STOP)
        txs = []
    else:
        raise ValueError(already)
    txs.append(disable_ecdsa(relayer, account, delegate))
    blockchain_test(
        pre=pre,
        blocks=[Block(txs=txs)],
        post={
            account: Account(
                code=Spec.ECDSA_DISABLED + delegate,
                storage={1: 2 * len(txs)},
            ),
        },
    )


@pytest.mark.parametrize("second", ["another_delegate", "zero_address"])
def test_the_last_pending_delegation_is_written(
    state_test: StateTestFiller, pre: Alloc, second: str
) -> None:
    """
    Replace a pending indicator when the instruction runs again in the
    same transaction, and leave it alone when the second address is zero.
    """
    wallet = pre.deploy_contract(
        code=Op.SSTORE(1, Op.SETSELFDELEGATE(Op.CALLDATALOAD(0)))
        + Op.SSTORE(2, Op.SETSELFDELEGATE(Op.CALLDATALOAD(32)))
    )
    first = pre.deploy_contract(code=Op.STOP)
    account = pre.fund_eoa(delegation=wallet)
    if second == "another_delegate":
        other = pre.deploy_contract(code=Op.INVALID)
        data, written, pushed = (
            Hash(first, left_padding=True) + Hash(other, left_padding=True),
            other,
            1,
        )
    else:
        data, written, pushed = (
            Hash(first, left_padding=True) + Hash(b"", left_padding=True),
            first,
            0,
        )
    tx = Transaction(
        sender=pre.fund_eoa(), to=account, data=data, gas_limit=500_000
    )
    state_test(
        pre=pre,
        tx=tx,
        post={
            account: Account(
                code=Spec.ECDSA_DISABLED + written, storage={1: 1, 2: pushed}
            ),
        },
    )


@pytest.mark.parametrize(
    "shape",
    [
        "cold_delegate",
        "warm_delegate",
        "current_delegate",
        "zero_address",
        "already_disabled",
        "second_in_the_transaction",
    ],
)
@pytest.mark.parametrize("gas", ["no_reservoir", "state_gas_reservoir"])
def test_gas_cost(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
    fork: Fork,
    shape: str,
    gas: str,
) -> None:
    """
    Charge the instruction's fixed cost, as regular gas only, on every
    execution of it: the measurement and the receipt hold with and
    without a state gas reservoir, and the block's gas used is the
    state gas of the storage writes alone. Slot 2 shows the shape was
    reached where the final code does not.
    """
    measured: Bytecode = CodeGasMeasure(
        code=Op.SETSELFDELEGATE(Op.CALLDATALOAD(0)),
        overhead_cost=Op.CALLDATALOAD(0).gas_cost(fork),
        extra_stack_items=1,
        sstore_key=1,
    )
    earlier = pre.deploy_contract(code=Op.INVALID)
    reached = 0
    if shape == "warm_delegate":
        measured = Op.POP(Op.BALANCE(Op.CALLDATALOAD(0))) + measured
    elif shape == "second_in_the_transaction":
        measured = Op.SSTORE(2, Op.SETSELFDELEGATE(earlier)) + measured
        reached = 1
    new_delegate = pre.deploy_contract(code=Op.STOP)
    relayer = pre.fund_eoa()
    txs = []
    if shape == "already_disabled":
        # Only the wallet the account is disabled to writes storage.
        measured = Op.SSTORE(2, 1) + measured
        wallet = pre.deploy_contract(code=measured)
        account = pre.fund_eoa(delegation=pre.deploy_contract(code=PROBE))
        reached = 1
        txs.append(disable_ecdsa(relayer, account, wallet))
    else:
        wallet = pre.deploy_contract(code=measured)
        account = pre.fund_eoa(delegation=wallet)
    argument = bytes(new_delegate)
    if shape == "zero_address":
        argument = b""
    elif shape == "current_delegate":
        argument = bytes(wallet)
    data = Hash(argument, left_padding=True)
    gas_used = (
        fork.transaction_intrinsic_cost_calculator()(
            calldata=data, return_cost_deducted_prior_execution=True
        )
        + fork.transaction_top_frame_execution_gas(
            recipient_type=RecipientType.DELEGATION_7702
        )
        + measured.gas_cost(fork)
    )
    expected_receipt = TransactionReceipt(gas_used=gas_used)
    # The header takes the larger of the block's regular and state gas.
    # State gas is the larger here, with room for the earlier disable.
    state_gas = measured.state_cost(fork)
    assert state_gas > 2 * (gas_used - state_gas)
    if gas == "no_reservoir":
        # Any state gas spills into the gas the measurement reads.
        tx = Transaction(
            sender=relayer,
            to=account,
            data=data,
            gas_limit=500_000,
            expected_receipt=expected_receipt,
        )
    elif gas == "state_gas_reservoir":
        # A reservoir for the storage writes: a cost charged as state
        # gas is drawn from it and not measured.
        tx = Transaction(
            sender=relayer,
            to=account,
            data=data,
            state_gas_reservoir=state_gas,
            expected_receipt=expected_receipt,
        )
    else:
        raise ValueError(gas)
    txs.append(tx)
    if shape == "zero_address":
        code = Spec.ECDSA_ENABLED + wallet
    else:
        code = Spec.ECDSA_DISABLED + argument
    blockchain_test(
        pre=pre,
        blocks=[Block(txs=txs, header_verify=Header(gas_used=state_gas))],
        post={
            account: Account(
                code=code,
                storage={
                    1: fork.gas_costs().OPCODE_SETSELFDELEGATE,
                    2: reached,
                },
            ),
        },
    )


def test_gas_cost_in_a_frame(
    state_test: StateTestFiller, pre: Alloc, fork: Fork
) -> None:
    """
    Charge the instruction's fixed cost as execution gas inside a frame
    of a frame transaction, which carries a state gas budget of its own.
    """
    measured = CodeGasMeasure(
        code=Op.SETSELFDELEGATE(Op.CALLDATALOAD(0)),
        overhead_cost=Op.CALLDATALOAD(0).gas_cost(fork),
        extra_stack_items=1,
        sstore_key=1,
    )
    wallet = pre.deploy_contract(code=measured)
    new_delegate = pre.deploy_contract(code=Op.STOP)
    account = pre.fund_eoa(delegation=wallet)
    relayer = pre.fund_eoa()
    tx = Transaction(
        sender=relayer,
        frames=[
            Frame.proof(relayer),
            Frame.verify(gas_limit=60_000),
            Frame.sender(
                target=account,
                data=Hash(new_delegate, left_padding=True),
                gas_limit=200_000,
                state_gas_limit=200_000,
            ),
        ],
    )
    state_test(
        pre=pre,
        tx=tx,
        post={
            account: Account(
                code=Spec.ECDSA_DISABLED + new_delegate,
                storage={1: fork.gas_costs().OPCODE_SETSELFDELEGATE},
            ),
        },
    )


@pytest.mark.with_all_call_opcodes
@pytest.mark.parametrize("delegate_warm", [True, False])
@pytest.mark.parametrize("indicator", ["ecdsa_enabled", "ecdsa_disabled"])
def test_a_call_charges_the_delegate_access(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
    fork: Fork,
    call_opcode: Op,
    indicator: str,
    delegate_warm: bool,
) -> None:
    """
    Charge a call to an account with an ECDSA-disabled indicator the
    access of its delegate, warm from the access list or cold, as for an
    EIP-7702 delegation.
    """
    delegate = pre.deploy_contract(code=Op.STOP)
    relayer = pre.fund_eoa()
    txs = []
    if indicator == "ecdsa_enabled":
        account = pre.fund_eoa(delegation=delegate)
        code = Spec.ECDSA_ENABLED + delegate
    elif indicator == "ecdsa_disabled":
        wallet = pre.deploy_contract(code=WALLET)
        account = pre.fund_eoa(delegation=wallet)
        txs.append(disable_ecdsa(relayer, account, delegate))
        code = Spec.ECDSA_DISABLED + delegate
    else:
        raise ValueError(indicator)
    call = call_opcode(
        gas=0,
        address=account,
        address_warm=False,
        delegated_address=True,
        delegated_address_warm=delegate_warm,
    )
    measurer = pre.deploy_contract(
        code=CodeGasMeasure(
            code=call, overhead_cost=0, extra_stack_items=1, sstore_key=0
        )
    )
    if delegate_warm:
        access_list = [AccessList(address=delegate, storage_keys=[])]
    else:
        access_list = []
    txs.append(
        Transaction(
            sender=relayer,
            to=measurer,
            access_list=access_list,
            gas_limit=200_000,
        )
    )
    blockchain_test(
        pre=pre,
        blocks=[Block(txs=txs)],
        post={
            measurer: Account(storage={0: call.gas_cost(fork)}),
            account: Account(code=code),
        },
    )


@pytest.mark.parametrize("delegate_warm", [True, False])
@pytest.mark.parametrize("indicator", ["ecdsa_enabled", "ecdsa_disabled"])
def test_a_transaction_to_the_account_charges_the_delegate_access(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
    fork: Fork,
    indicator: str,
    delegate_warm: bool,
) -> None:
    """
    Charge a transaction to an account with an ECDSA-disabled indicator
    the access of its delegate, warm from the access list or cold, as for
    an EIP-7702 delegation.
    """
    delegate = pre.deploy_contract(code=Op.STOP)
    relayer = pre.fund_eoa()
    txs = []
    if indicator == "ecdsa_enabled":
        account = pre.fund_eoa(delegation=delegate)
        code = Spec.ECDSA_ENABLED + delegate
    elif indicator == "ecdsa_disabled":
        wallet = pre.deploy_contract(code=WALLET)
        account = pre.fund_eoa(delegation=wallet)
        txs.append(disable_ecdsa(relayer, account, delegate))
        code = Spec.ECDSA_DISABLED + delegate
    else:
        raise ValueError(indicator)
    if delegate_warm:
        access_list = [AccessList(address=delegate, storage_keys=[])]
    else:
        access_list = []
    access = fork.transaction_top_frame_execution_gas(
        recipient_type=RecipientType.DELEGATION_7702,
        delegation_warm=delegate_warm,
    )
    intrinsic = fork.transaction_intrinsic_cost_calculator()(
        access_list=access_list
    )
    txs.append(
        Transaction(
            sender=relayer,
            to=account,
            access_list=access_list,
            gas_limit=100_000,
            expected_receipt=TransactionReceipt(gas_used=intrinsic + access),
        )
    )
    blockchain_test(
        pre=pre, blocks=[Block(txs=txs)], post={account: Account(code=code)}
    )


@pytest.mark.parametrize("skipped_for", ["ecdsa_disabled", "wrong_nonce"])
def test_a_skipped_authorization_costs_its_intrinsic_gas(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
    fork: Fork,
    skipped_for: str,
) -> None:
    """
    Charge nothing beyond the intrinsic cost for an authorization skipped
    because its authority is ECDSA-disabled, as for one skipped for a
    wrong nonce.
    """
    wallet = pre.deploy_contract(code=WALLET)
    other = pre.deploy_contract(code=Op.STOP)
    account = pre.fund_eoa(delegation=wallet)
    relayer = pre.fund_eoa()
    txs = []
    if skipped_for == "ecdsa_disabled":
        txs.append(disable_ecdsa(relayer, account, wallet))
        code = Spec.ECDSA_DISABLED + wallet
        nonce = state_nonce = int(account.nonce)
    elif skipped_for == "wrong_nonce":
        code = Spec.ECDSA_ENABLED + wallet
        nonce = int(account.nonce) + 1
        state_nonce = nonce - 1
    else:
        raise ValueError(skipped_for)
    intrinsic = fork.transaction_intrinsic_cost_calculator()(
        authorization_list_or_count=1
    )
    txs.append(
        Transaction(
            sender=relayer,
            to=other,
            gas_limit=200_000,
            authorization_list=[
                AuthorizationTuple(address=other, nonce=nonce, signer=account)
            ],
            expected_receipt=TransactionReceipt(gas_used=intrinsic),
        )
    )
    # The nonce in the state shows which check skipped the authorization.
    blockchain_test(
        pre=pre,
        blocks=[Block(txs=txs)],
        post={account: Account(code=code, nonce=state_nonce)},
    )


@pytest.mark.with_all_create_opcodes
@pytest.mark.parametrize("initcode", ["runs_the_instruction", "control"])
def test_halts_in_an_account_under_construction(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    create_opcode: Op,
    initcode: str,
) -> None:
    """
    Halt in initcode: an account under construction has no delegation.
    The control spends more than the instruction is charged, so the
    creation does not fail for gas.
    """
    if initcode == "control":
        creation = sum(Op.POP(Op.EXTCODESIZE(0x1000 + i)) for i in range(4))
        creation += Op.STOP
        assert (
            creation.gas_cost(fork) > fork.gas_costs().OPCODE_SETSELFDELEGATE
        )
    elif initcode == "runs_the_instruction":
        creation = Op.SETSELFDELEGATE(Op.ADDRESS) + Op.STOP
    else:
        raise ValueError(initcode)
    factory = pre.deploy_contract(
        code=Op.MSTORE(0, Op.CALLDATALOAD(0))
        + Op.MSTORE(0, create_opcode(value=0, offset=0, size=len(creation)))
        + Op.RETURN(0, 32)
    )
    created = Address(0)
    if initcode == "control":
        created = compute_create_address(
            address=factory, nonce=1, initcode=creation, opcode=create_opcode
        )
    storage = Storage()
    caller = pre.deploy_contract(
        code=Op.MSTORE(0, Op.CALLDATALOAD(0))
        + Op.SSTORE(
            storage.store_next(1, "factory returns"),
            # Not all the gas: a halt burns what the creation was given.
            Op.CALL(
                gas=300_000,
                address=factory,
                args_size=32,
                ret_offset=32,
                ret_size=32,
            ),
        )
        + Op.SSTORE(
            storage.store_next(created, "created"),
            Op.MLOAD(32),
        )
    )
    tx = Transaction(
        sender=pre.fund_eoa(),
        to=caller,
        data=bytes(creation).ljust(32, b"\0"),
        gas_limit=1_000_000,
    )
    state_test(pre=pre, tx=tx, post={caller: Account(storage=storage)})


@pytest.mark.parametrize("retired", [True, False])
@pytest.mark.parametrize("clear", [False, True])
def test_disabled_key_authorizes_no_delegation(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
    fork: Fork,
    clear: bool,
    retired: bool,
) -> None:
    """
    Skip an EIP-7702 authorization signed by an account whose delegation
    is ECDSA-disabled, also one that would clear the delegation, and let
    the account's code redelegate it. The same authorization applies
    while the key is not retired. Either way the authority is warm, as
    EIP-7702 warms an authority before it checks its code.
    """
    wallet = pre.deploy_contract(code=WALLET)
    other = pre.deploy_contract(code=Op.STOP)
    last = pre.deploy_contract(code=Op.INVALID)
    account = pre.fund_eoa(delegation=wallet)
    relayer = pre.fund_eoa()
    measurer = pre.deploy_contract(
        code=CodeGasMeasure(
            code=Op.BALANCE(account),
            overhead_cost=Op.PUSH20(account).gas_cost(fork),
            extra_stack_items=1,
            sstore_key=0,
        )
    )
    warm = Op.BALANCE.with_metadata(address_warm=True).gas_cost(fork)
    txs = []
    if retired:
        txs.append(disable_ecdsa(relayer, account, wallet))
    txs.append(
        Transaction(
            sender=relayer,
            to=measurer,
            gas_limit=200_000,
            authorization_list=[
                AuthorizationTuple(
                    address=0 if clear else other,
                    nonce=account.nonce,
                    signer=account,
                )
            ],
        )
    )
    if retired:
        txs.append(
            Transaction(
                sender=relayer,
                to=account,
                data=Hash(last, left_padding=True),
                gas_limit=200_000,
            )
        )
        after = Account(
            code=Spec.ECDSA_DISABLED + last,
            nonce=account.nonce,
            storage={1: 1},
        )
    elif clear:
        after = Account(code=b"", nonce=int(account.nonce) + 1)
    else:
        after = Account(
            code=Spec.ECDSA_ENABLED + other, nonce=int(account.nonce) + 1
        )
    blockchain_test(
        pre=pre,
        blocks=[Block(txs=txs)],
        post={account: after, measurer: Account(storage={0: warm})},
    )


def test_the_running_code_stays_loaded(
    state_test: StateTestFiller, pre: Alloc
) -> None:
    """
    Keep `CODESIZE` and `CODECOPY` on the code the frame loaded, and
    `EXTCODEHASH` and `EXTCODECOPY` of its own address on the old
    indicator, after the instruction runs in that frame.
    """
    code = (
        Op.SSTORE(1, Op.SETSELFDELEGATE(Op.CALLDATALOAD(0)))
        + Op.SSTORE(2, Op.CODESIZE)
        + Op.CODECOPY(0, 0, 32)
        + Op.SSTORE(3, Op.MLOAD(0))
        + Op.SSTORE(4, Op.EXTCODEHASH(Op.ADDRESS))
        + Op.EXTCODECOPY(Op.ADDRESS, 0, 0, 32)
        + Op.SSTORE(5, Op.MLOAD(0))
    )
    wallet = pre.deploy_contract(code=code)
    new_delegate = pre.deploy_contract(code=Op.STOP)
    account = pre.fund_eoa(delegation=wallet)
    old_indicator = Spec.ECDSA_ENABLED + wallet
    tx = Transaction(
        sender=pre.fund_eoa(),
        to=account,
        data=Hash(new_delegate, left_padding=True),
        gas_limit=2_000_000,
    )
    state_test(
        pre=pre,
        tx=tx,
        post={
            account: Account(
                code=Spec.ECDSA_DISABLED + new_delegate,
                storage={
                    1: 1,
                    2: len(code),
                    3: Hash(bytes(code)[:32]),
                    4: Bytes(old_indicator).keccak256(),
                    5: Hash(old_indicator, right_padding=True),
                },
            ),
        },
    )


def test_code_reads_return_the_disabled_indicator(
    blockchain_test: BlockchainTestFiller, pre: Alloc
) -> None:
    """
    Return the 23-byte indicator of an ECDSA-disabled account to
    `EXTCODESIZE`, `EXTCODECOPY` and `EXTCODEHASH`, not its delegate's code.
    """
    wallet = pre.deploy_contract(code=WALLET)
    account = pre.fund_eoa(delegation=wallet)
    relayer = pre.fund_eoa()
    indicator = Spec.ECDSA_DISABLED + wallet
    storage = Storage()
    observer = pre.deploy_contract(
        code=Op.SSTORE(
            storage.store_next(len(indicator)), Op.EXTCODESIZE(account)
        )
        + Op.EXTCODECOPY(account, 0, 0, 32)
        + Op.SSTORE(
            storage.store_next(Hash(indicator, right_padding=True)),
            Op.MLOAD(0),
        )
        + Op.SSTORE(
            storage.store_next(Bytes(indicator).keccak256()),
            Op.EXTCODEHASH(account),
        )
    )
    txs = [
        disable_ecdsa(relayer, account, wallet),
        Transaction(sender=relayer, to=observer, gas_limit=1_000_000),
    ]
    blockchain_test(
        pre=pre,
        blocks=[Block(txs=txs)],
        post={
            observer: Account(storage=storage),
            account: Account(code=indicator),
        },
    )


REPORTER = (
    Op.MSTORE(0, Op.ADDRESS) + Op.MSTORE(32, Op.CALLVALUE) + Op.RETURN(0, 64)
)
"""Delegate code that returns the address it runs as and its call value."""


def call_a_disabled_account(
    blockchain_test: BlockchainTestFiller, pre: Alloc, call: Op, value: int
) -> None:
    """
    Fill a test in which `call`, carrying `value`, reaches an account
    whose ECDSA-disabled indicator points at `REPORTER`.
    """
    wallet = pre.deploy_contract(code=WALLET)
    reporter = pre.deploy_contract(code=REPORTER)
    account = pre.fund_eoa(delegation=wallet)
    relayer = pre.fund_eoa()
    if value:
        attempt = call(address=account, value=value, ret_size=64)
    else:
        attempt = call(address=account, ret_size=64)
    storage = Storage()
    succeeds = storage.store_next(1, "call succeeds")
    runs_as = storage.store_next(account, "delegate runs as")
    receives = storage.store_next(value, "delegate receives")
    caller = pre.deploy_contract(
        code=Op.SSTORE(succeeds, attempt)
        + Op.SSTORE(runs_as, Op.MLOAD(0))
        + Op.SSTORE(receives, Op.MLOAD(32)),
        balance=value,
    )
    if call in (Op.CALL, Op.STATICCALL):
        gained = value
    elif call in (Op.CALLCODE, Op.DELEGATECALL):
        # The delegate runs as the caller, which keeps the value.
        storage[runs_as] = caller
        gained = 0
    else:
        raise ValueError(call)
    txs = [
        disable_ecdsa(relayer, account, reporter),
        Transaction(sender=relayer, to=caller, gas_limit=1_000_000),
    ]
    blockchain_test(
        pre=pre,
        blocks=[Block(txs=txs)],
        post={
            caller: Account(storage=storage),
            account: Account(
                code=Spec.ECDSA_DISABLED + reporter,
                balance_change=gained,
            ),
        },
    )


@pytest.mark.with_all_call_opcodes
def test_a_call_runs_the_delegate_of_a_disabled_account(
    blockchain_test: BlockchainTestFiller, pre: Alloc, call_opcode: Op
) -> None:
    """
    Run the delegate's code for a call to an account with an
    ECDSA-disabled indicator, in the context the call opcode gives it.
    """
    call_a_disabled_account(blockchain_test, pre, call_opcode, 0)


@pytest.mark.with_all_call_opcodes(
    selector=lambda call_opcode: "value" in call_opcode.kwargs
)
def test_a_call_with_value_runs_the_delegate_of_a_disabled_account(
    blockchain_test: BlockchainTestFiller, pre: Alloc, call_opcode: Op
) -> None:
    """
    Move the value of a call to an account with an ECDSA-disabled
    indicator and run the delegate's code with it.
    """
    call_a_disabled_account(blockchain_test, pre, call_opcode, 1)


def test_a_transaction_with_value_runs_the_delegate_of_a_disabled_account(
    blockchain_test: BlockchainTestFiller, pre: Alloc
) -> None:
    """
    Move the value of a transaction to an account with an ECDSA-disabled
    indicator and run the delegate's code with it.
    """
    wallet = pre.deploy_contract(code=WALLET)
    recorder = pre.deploy_contract(code=Op.SSTORE(2, Op.CALLVALUE))
    account = pre.fund_eoa(delegation=wallet)
    relayer = pre.fund_eoa()
    txs = [
        disable_ecdsa(relayer, account, recorder),
        Transaction(sender=relayer, to=account, value=3, gas_limit=500_000),
    ]
    blockchain_test(
        pre=pre,
        blocks=[Block(txs=txs)],
        post={
            account: Account(
                code=Spec.ECDSA_DISABLED + recorder,
                storage={1: 1, 2: 3},
                balance_change=3,
            ),
        },
    )


@pytest.mark.with_all_call_opcodes
@pytest.mark.with_all_precompiles
def test_a_call_to_a_precompile_delegate_runs_no_code(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
    call_opcode: Op,
    precompile: int,
) -> None:
    """
    Run no code for a call to an account whose ECDSA-disabled indicator
    points at a precompile, as for an EIP-7702 delegation: the call
    succeeds without the gas the precompile would need.
    """
    wallet = pre.deploy_contract(code=WALLET)
    account = pre.fund_eoa(delegation=wallet)
    relayer = pre.fund_eoa()
    storage = Storage()
    caller = pre.deploy_contract(
        code=Op.SSTORE(
            storage.store_next(1, "call succeeds"),
            call_opcode(gas=0, address=account),
        )
    )
    txs = [
        disable_ecdsa(relayer, account, Address(precompile)),
        Transaction(sender=relayer, to=caller, gas_limit=500_000),
    ]
    blockchain_test(
        pre=pre,
        blocks=[Block(txs=txs)],
        post={
            caller: Account(storage=storage),
            account: Account(
                code=Spec.ECDSA_DISABLED + Address(precompile), storage={1: 1}
            ),
        },
    )


@pytest.mark.with_all_precompiles
def test_a_transaction_to_a_precompile_delegate_runs_no_code(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
    fork: Fork,
    precompile: int,
) -> None:
    """
    Run no code for a transaction to an account whose ECDSA-disabled
    indicator points at a precompile, as for an EIP-7702 delegation: it
    is charged the precompile's warm access and nothing for running it.
    """
    wallet = pre.deploy_contract(code=WALLET)
    account = pre.fund_eoa(delegation=wallet)
    relayer = pre.fund_eoa()
    intrinsic = fork.transaction_intrinsic_cost_calculator()()
    access = fork.transaction_top_frame_execution_gas(
        recipient_type=RecipientType.DELEGATION_7702, delegation_warm=True
    )
    txs = [
        disable_ecdsa(relayer, account, Address(precompile)),
        Transaction(
            sender=relayer,
            to=account,
            gas_limit=100_000,
            expected_receipt=TransactionReceipt(gas_used=intrinsic + access),
        ),
    ]
    blockchain_test(
        pre=pre,
        blocks=[Block(txs=txs)],
        post={
            account: Account(
                code=Spec.ECDSA_DISABLED + Address(precompile), storage={1: 1}
            ),
        },
    )


@pytest.mark.with_all_call_opcodes
@pytest.mark.parametrize(
    "delegate",
    [
        "an_ecdsa_enabled_account",
        "an_ecdsa_disabled_account",
        "an_ecdsa_disabled_account_of_an_enabled_one",
        "itself",
    ],
)
def test_a_delegation_is_followed_once(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
    fork: Fork,
    call_opcode: Op,
    delegate: str,
) -> None:
    """
    Halt a call to an account whose indicator points at a delegated
    account, or at the account itself: the code that runs is the
    indicator found there, which is not followed again, whichever of the
    two is ECDSA-disabled.
    """
    probe = pre.deploy_contract(code=PROBE)
    last = pre.deploy_contract(code=Op.STOP)
    relayer = pre.fund_eoa()
    txs = []
    post: dict[Address, Account] = {}
    if delegate == "an_ecdsa_enabled_account":
        target = pre.fund_eoa(delegation=last)
        account = pre.fund_eoa(delegation=probe)
        post[target] = Account(code=Spec.ECDSA_ENABLED + last)
    elif delegate == "an_ecdsa_disabled_account":
        target = pre.fund_eoa(delegation=probe)
        account = pre.fund_eoa(delegation=probe)
        txs.append(disable_ecdsa(relayer, target, last))
        post[target] = Account(code=Spec.ECDSA_DISABLED + last)
    elif delegate == "an_ecdsa_disabled_account_of_an_enabled_one":
        target = pre.fund_eoa(delegation=probe)
        account = pre.fund_eoa(delegation=target)
        txs.append(disable_ecdsa(relayer, target, last))
        post[target] = Account(code=Spec.ECDSA_DISABLED + last)
    elif delegate == "itself":
        target = account = pre.fund_eoa(delegation=probe)
    else:
        raise ValueError(delegate)
    if delegate == "an_ecdsa_disabled_account_of_an_enabled_one":
        post[account] = Account(code=Spec.ECDSA_ENABLED + target, storage={})
    else:
        txs.append(disable_ecdsa(relayer, account, target))
        post[account] = Account(code=Spec.ECDSA_DISABLED + target, storage={})
    # Not all the gas: a halt burns what the call was given.
    given = 100_000
    measured = call_opcode(
        gas=given,
        address=account,
        address_warm=False,
        delegated_address=True,
        delegated_address_warm=delegate == "itself",
    )
    storage = Storage()
    caller = pre.deploy_contract(
        code=CodeGasMeasure(
            code=measured,
            extra_stack_items=1,
            sstore_key=storage.store_next(
                measured.gas_cost(fork) + given, "gas the call costs"
            ),
        )
        + Op.SSTORE(
            storage.store_next(0, "call fails"),
            call_opcode(gas=given, address=account),
        )
        + Op.SSTORE(storage.store_next(1, "reached"), 1)
    )
    post[caller] = Account(storage=storage)
    txs.append(Transaction(sender=relayer, to=caller, gas_limit=500_000))
    # A transaction to the account halts the same way and burns its gas.
    txs.append(
        Transaction(
            sender=relayer,
            to=account,
            gas_limit=given,
            expected_receipt=TransactionReceipt(gas_used=given),
        )
    )
    blockchain_test(pre=pre, blocks=[Block(txs=txs)], post=post)


@pytest.mark.with_all_call_opcodes
def test_delegates_to_an_address_without_an_account(
    blockchain_test: BlockchainTestFiller, pre: Alloc, call_opcode: Op
) -> None:
    """
    Disable ECDSA with a delegate that is not in the state: the
    instruction reads no account but its own. A call to the account then
    runs no code.
    """
    wallet = pre.deploy_contract(code=WALLET)
    account = pre.fund_eoa(delegation=wallet)
    relayer = pre.fund_eoa()
    nowhere = pre.fund_eoa(amount=0)
    storage = Storage()
    caller = pre.deploy_contract(
        code=Op.SSTORE(
            storage.store_next(1, "call succeeds"),
            call_opcode(address=account),
        )
    )
    txs = [
        disable_ecdsa(relayer, account, nowhere),
        Transaction(sender=relayer, to=caller, gas_limit=500_000),
    ]
    blockchain_test(
        pre=pre,
        blocks=[Block(txs=txs)],
        post={
            caller: Account(storage=storage),
            account: Account(
                code=Spec.ECDSA_DISABLED + nowhere, storage={1: 1}
            ),
            nowhere: Account.NONEXISTENT,
        },
    )


def test_the_new_delegate_stays_cold(
    state_test: StateTestFiller, pre: Alloc, fork: Fork
) -> None:
    """
    Leave the new delegate out of the accessed addresses: reading its
    balance after the instruction costs a cold access.
    """
    wallet = pre.deploy_contract(
        code=Op.SSTORE(1, Op.SETSELFDELEGATE(Op.CALLDATALOAD(0)))
        + CodeGasMeasure(
            code=Op.BALANCE(Op.CALLDATALOAD(0)),
            overhead_cost=Op.CALLDATALOAD(0).gas_cost(fork),
            extra_stack_items=1,
            sstore_key=2,
        )
    )
    new_delegate = pre.deploy_contract(code=Op.STOP)
    account = pre.fund_eoa(delegation=wallet)
    cold = Op.BALANCE.with_metadata(address_warm=False).gas_cost(fork)
    state_test(
        pre=pre,
        tx=disable_ecdsa(pre.fund_eoa(), account, new_delegate),
        post={
            account: Account(
                code=Spec.ECDSA_DISABLED + new_delegate,
                storage={1: 1, 2: cold},
            ),
        },
    )


def test_the_write_leaves_the_new_delegate_cold(
    state_test: StateTestFiller, pre: Alloc, fork: Fork
) -> None:
    """
    Leave the new delegate out of the accessed addresses when a frame's
    pending indicator is written: reading its balance in the next frame
    costs a cold access.
    """
    wallet = pre.deploy_contract(code=PROBE)
    new_delegate = pre.deploy_contract(code=Op.STOP)
    account = pre.fund_eoa(delegation=wallet)
    meter = pre.deploy_contract(
        code=CodeGasMeasure(
            code=Op.BALANCE(Op.CALLDATALOAD(0)),
            overhead_cost=Op.CALLDATALOAD(0).gas_cost(fork),
            extra_stack_items=1,
            sstore_key=1,
        )
    )
    relayer = pre.fund_eoa()
    data = Hash(new_delegate, left_padding=True)
    budget = {"gas_limit": 200_000, "state_gas_limit": 200_000}
    tx = Transaction(
        sender=relayer,
        frames=[
            Frame.proof(relayer),
            Frame.verify(gas_limit=60_000),
            Frame.sender(target=account, data=data, **budget),
            Frame.sender(target=meter, data=data, **budget),
        ],
    )
    cold = Op.BALANCE.with_metadata(address_warm=False).gas_cost(fork)
    state_test(
        pre=pre,
        tx=tx,
        post={
            account: Account(code=Spec.ECDSA_DISABLED + new_delegate),
            meter: Account(storage={1: cold}),
        },
    )


@pytest.mark.parametrize(
    "shape",
    [
        "first_disable",
        "new_delegate",
        "same_delegate",
        "zero_address",
        "reverted",
        "two_frames",
    ],
)
def test_block_access_list_holds_the_write(
    blockchain_test: BlockchainTestFiller, pre: Alloc, shape: str
) -> None:
    """
    Record the write in the block access list as one code change of the
    account, at the index of its transaction, and none for an instruction
    that leaves the code as it was. The first disable changes the code
    even for the delegate the account already has. The old delegate is
    read, and the instruction's argument is not an access.
    """
    code = Op.POP(Op.SETSELFDELEGATE(Op.CALLDATALOAD(0))) + Conditional(
        condition=Op.CALLDATALOAD(32),
        if_true=Op.REVERT(0, 0),
        if_false=Op.STOP,
    )
    wallet = pre.deploy_contract(code=code)
    next_wallet = pre.deploy_contract(code=code)
    new_delegate = pre.deploy_contract(code=Op.STOP)
    account = pre.fund_eoa(delegation=wallet)
    relayer = pre.fund_eoa()
    budget = {"gas_limit": 200_000, "state_gas_limit": 200_000}
    earlier = disable_ecdsa(relayer, account, wallet)
    unrelated = Transaction(
        sender=pre.fund_eoa(), to=pre.deploy_contract(code=Op.STOP)
    )

    written = wallet
    blocks = [Block(txs=[earlier])]
    if shape == "first_disable":
        tx = earlier
        blocks = []
    elif shape == "new_delegate":
        tx = disable_ecdsa(relayer, account, new_delegate)
        written = new_delegate
    elif shape == "same_delegate":
        tx = disable_ecdsa(relayer, account, wallet)
    elif shape == "zero_address":
        tx = disable_ecdsa(relayer, account, Address(0))
    elif shape == "reverted":
        tx = Transaction(
            sender=relayer,
            to=account,
            data=Hash(new_delegate, left_padding=True) + Hash(1),
            gas_limit=500_000,
        )
    elif shape == "two_frames":
        tx = Transaction(
            sender=relayer,
            frames=[
                Frame.proof(relayer),
                Frame.verify(gas_limit=60_000),
                Frame.sender(
                    target=account,
                    data=Hash(next_wallet, left_padding=True),
                    **budget,
                ),
                Frame.sender(
                    target=account,
                    data=Hash(new_delegate, left_padding=True),
                    **budget,
                ),
            ],
        )
        written = new_delegate
    else:
        raise ValueError(shape)

    code_changes = []
    if written != wallet or shape == "first_disable":
        code_changes.append(
            BalCodeChange(
                block_access_index=2,
                new_code=Spec.ECDSA_DISABLED + written,
            )
        )
    blocks.append(
        Block(
            txs=[unrelated, tx],
            expected_block_access_list=BlockAccessListExpectation(
                account_expectations={
                    account: BalAccountExpectation(code_changes=code_changes),
                    wallet: BalAccountExpectation.empty(),
                    new_delegate: None,
                }
            ),
        )
    )
    blockchain_test(
        pre=pre,
        blocks=blocks,
        post={account: Account(code=Spec.ECDSA_DISABLED + written)},
    )


@pytest.mark.parametrize(
    "transaction", ["regular", "redelegation", "two_accounts", "frame"]
)
def test_the_write_costs_no_gas(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
    fork: Fork,
    transaction: str,
) -> None:
    """
    Charge the transaction, or the frame of a frame transaction, that
    runs the instruction for the delegate's access and the code it runs,
    and nothing for the write when it ends: the first of an account, a
    redelegation, or the writes of two accounts.
    """
    wallet = pre.deploy_contract(code=PROBE)
    new_delegate = pre.deploy_contract(code=Op.STOP)
    account = pre.fund_eoa(delegation=wallet)
    relayer = pre.fund_eoa()
    data = Hash(new_delegate, left_padding=True)
    intrinsic = fork.transaction_intrinsic_cost_calculator()
    cold_access = fork.transaction_top_frame_execution_gas(
        recipient_type=RecipientType.DELEGATION_7702
    )
    txs = []
    post = {account: Account(code=Spec.ECDSA_DISABLED + new_delegate)}
    if transaction in ("regular", "redelegation"):
        if transaction == "redelegation":
            txs.append(disable_ecdsa(relayer, account, wallet))
        gas_used = (
            intrinsic(calldata=data, return_cost_deducted_prior_execution=True)
            + cold_access
            + PROBE.gas_cost(fork)
        )
        to: Address = account
    elif transaction == "two_accounts":
        fixed = Op.SETSELFDELEGATE(new_delegate) + Op.STOP
        other_wallet = pre.deploy_contract(code=fixed)
        other = pre.fund_eoa(delegation=other_wallet)
        account = pre.fund_eoa(delegation=pre.deploy_contract(code=fixed))
        both = Bytecode()
        for address in (account, other):
            both += Op.POP(
                Op.CALL(
                    gas=100_000,
                    address=address,
                    address_warm=False,
                    delegated_address=True,
                    delegated_address_warm=False,
                )
            )
        data = Hash(0)
        gas_used = (
            intrinsic(calldata=data, return_cost_deducted_prior_execution=True)
            + both.gas_cost(fork)
            + 2 * fixed.gas_cost(fork)
        )
        to = pre.deploy_contract(code=both)
        post = {
            account: Account(code=Spec.ECDSA_DISABLED + new_delegate),
            other: Account(code=Spec.ECDSA_DISABLED + new_delegate),
        }
    elif transaction == "frame":
        tx = Transaction(
            sender=relayer,
            frames=[
                Frame.proof(relayer),
                Frame.verify(gas_limit=60_000, pin_gas=False),
                Frame.sender(
                    target=account,
                    data=data,
                    code=PROBE,
                    delegated=True,
                    gas_limit=200_000,
                    state_gas_limit=200_000,
                ),
            ],
        ).resolve_frames(fork)
    else:
        raise ValueError(transaction)
    if transaction != "frame":
        # The receipt shows the execution only above the data floor.
        assert gas_used > fork.transaction_data_floor_cost_calculator()(
            data=data
        )
        tx = Transaction(
            sender=relayer,
            to=to,
            data=data,
            gas_limit=400_000,
            expected_receipt=TransactionReceipt(gas_used=gas_used),
        )
    txs.append(tx)
    blockchain_test(pre=pre, blocks=[Block(txs=txs)], post=post)


@pytest.mark.parametrize("gas", ["its_cost", "one_less"])
def test_runs_out_of_gas_below_its_cost(
    state_test: StateTestFiller, pre: Alloc, fork: Fork, gas: str
) -> None:
    """
    Run in a call given exactly the gas the instruction and its argument
    cost, and halt out of gas in a call given one less.
    """
    wallet = pre.deploy_contract(code=PROBE)
    new_delegate = pre.deploy_contract(code=Op.STOP)
    account = pre.fund_eoa(delegation=wallet)
    if gas == "its_cost":
        given = PROBE.gas_cost(fork)
        succeeds = 1
        code = Spec.ECDSA_DISABLED + new_delegate
    elif gas == "one_less":
        given = PROBE.gas_cost(fork) - 1
        succeeds = 0
        code = Spec.ECDSA_ENABLED + wallet
    else:
        raise ValueError(gas)
    storage = Storage()
    caller = pre.deploy_contract(
        code=Op.MSTORE(0, Op.CALLDATALOAD(0))
        + Op.SSTORE(
            storage.store_next(succeeds, "call succeeds"),
            Op.CALL(gas=given, address=account, args_size=32),
        )
        + Op.SSTORE(storage.store_next(1, "reached"), 1)
    )
    state_test(
        pre=pre,
        tx=disable_ecdsa(pre.fund_eoa(), caller, new_delegate),
        post={
            caller: Account(storage=storage),
            account: Account(code=code),
        },
    )


@pytest.mark.parametrize("signed_for", ["any_chain", "this_chain"])
def test_other_authorizations_apply_beside_a_skipped_one(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
    chain_config: ChainConfig,
    signed_for: str,
) -> None:
    """
    Skip only the authorization of the ECDSA-disabled authority in a
    list, whichever chain it is signed for: the ones before and after it
    apply.
    """
    wallet = pre.deploy_contract(code=WALLET)
    other = pre.deploy_contract(code=Op.STOP)
    account = pre.fund_eoa(delegation=wallet)
    before = pre.fund_eoa()
    after = pre.fund_eoa()
    relayer = pre.fund_eoa()
    if signed_for == "any_chain":
        chain_id = 0
    elif signed_for == "this_chain":
        chain_id = chain_config.chain_id
    else:
        raise ValueError(signed_for)
    txs = [
        disable_ecdsa(relayer, account, wallet),
        Transaction(
            sender=relayer,
            to=other,
            gas_limit=1_000_000,
            authorization_list=[
                AuthorizationTuple(
                    address=other, nonce=before.nonce, signer=before
                ),
                AuthorizationTuple(
                    chain_id=chain_id,
                    address=other,
                    nonce=account.nonce,
                    signer=account,
                ),
                AuthorizationTuple(
                    address=other, nonce=after.nonce, signer=after
                ),
            ],
        ),
    ]
    applied = Spec.ECDSA_ENABLED + other
    blockchain_test(
        pre=pre,
        blocks=[Block(txs=txs)],
        post={
            before: Account(code=applied, nonce=int(before.nonce) + 1),
            account: Account(
                code=Spec.ECDSA_DISABLED + wallet, nonce=account.nonce
            ),
            after: Account(code=applied, nonce=int(after.nonce) + 1),
        },
    )


@pytest.mark.parametrize(
    "ending",
    [pytest.param("stop", marks=pytest.mark.exception_test), "revert"],
)
def test_disabled_account_signs_no_later_transaction_of_the_block(
    blockchain_test: BlockchainTestFiller, pre: Alloc, ending: str
) -> None:
    """
    Reject a block in which an account signs a transaction after an
    earlier transaction of the block disabled its ECDSA key: the sender
    is checked against the state its transaction runs on. The block is
    valid when the frame that ran the instruction reverted.
    """
    wallet = pre.deploy_contract(
        code=Op.POP(Op.SETSELFDELEGATE(Op.CALLDATALOAD(0))) + ENDINGS[ending]
    )
    account = pre.fund_eoa(delegation=wallet)
    recorder = pre.deploy_contract(code=Op.SSTORE(0, Op.CALLER))
    signed = Transaction(sender=account, to=recorder, gas_limit=200_000)
    if ending == "stop":
        signed.error = TransactionException.SENDER_NOT_EOA
        recorded = Account(storage={})
    elif ending == "revert":
        recorded = Account(storage={0: account})
    else:
        raise ValueError(ending)
    blockchain_test(
        pre=pre,
        blocks=[
            Block(
                txs=[disable_ecdsa(pre.fund_eoa(), account, wallet), signed],
                exception=signed.error,
            )
        ],
        post={
            recorder: recorded,
            account: Account(code=Spec.ECDSA_ENABLED + wallet),
        },
    )


def test_selfdestruct_keeps_the_pending_delegation(
    state_test: StateTestFiller, pre: Alloc
) -> None:
    """
    Write the indicator when the frame that ran the instruction ends
    with `SELFDESTRUCT`, which only moves the balance of an account that
    the transaction did not create.
    """
    heir = pre.fund_eoa(amount=0)
    wallet = pre.deploy_contract(
        code=Op.POP(Op.SETSELFDELEGATE(Op.CALLDATALOAD(0)))
        + Op.SELFDESTRUCT(heir)
    )
    new_delegate = pre.deploy_contract(code=Op.STOP)
    account = pre.fund_eoa(amount=7, delegation=wallet)
    state_test(
        pre=pre,
        tx=disable_ecdsa(pre.fund_eoa(), account, new_delegate),
        post={
            account: Account(
                code=Spec.ECDSA_DISABLED + new_delegate, balance=0
            ),
            heir: Account(balance=7),
        },
    )


def test_every_pending_delegation_is_written(
    state_test: StateTestFiller, pre: Alloc
) -> None:
    """
    Write the indicator of each account that ran the instruction in the
    transaction.
    """
    wallet = pre.deploy_contract(code=WALLET)
    new_delegate = pre.deploy_contract(code=Op.STOP)
    accounts = [pre.fund_eoa(delegation=wallet) for _ in range(3)]
    caller = pre.deploy_contract(
        code=Op.MSTORE(0, Op.CALLDATALOAD(0))
        + sum(
            Op.POP(Op.CALL(address=account, args_size=32))
            for account in accounts
        )
    )
    disabled = Account(code=Spec.ECDSA_DISABLED + new_delegate, storage={1: 1})
    state_test(
        pre=pre,
        tx=disable_ecdsa(pre.fund_eoa(), caller, new_delegate),
        post=dict.fromkeys(accounts, disabled),
    )


@pytest.mark.parametrize("ending", ["stop", "revert", "halt"])
def test_failed_inner_frame_keeps_the_outer_pending_delegation(
    state_test: StateTestFiller, pre: Alloc, ending: str
) -> None:
    """
    Restore the indicator that was pending when a frame was entered, not
    the account's code, when that frame runs the instruction again and
    reverts or halts.
    """
    wallet = pre.deploy_contract(
        code=Conditional(
            condition=Op.EQ(Op.CALLDATASIZE, 32),
            if_true=Op.POP(Op.SETSELFDELEGATE(Op.CALLDATALOAD(0)))
            + ENDINGS[ending],
            if_false=Op.SSTORE(1, Op.SETSELFDELEGATE(Op.CALLDATALOAD(0)))
            + Op.MSTORE(0, Op.CALLDATALOAD(32))
            # Not all the gas: a halt burns what the call was given.
            + Op.SSTORE(
                2, Op.CALL(gas=100_000, address=Op.ADDRESS, args_size=32)
            )
            + Op.SSTORE(3, 1),
        )
    )
    outer = pre.deploy_contract(code=Op.STOP)
    inner = pre.deploy_contract(code=Op.INVALID)
    account = pre.fund_eoa(delegation=wallet)
    tx = Transaction(
        sender=pre.fund_eoa(),
        to=account,
        data=Hash(outer, left_padding=True) + Hash(inner, left_padding=True),
        gas_limit=1_000_000,
    )
    if ending == "stop":
        written = inner
    elif ending in ("revert", "halt"):
        written = outer
    else:
        raise ValueError(ending)
    state_test(
        pre=pre,
        tx=tx,
        post={
            account: Account(
                code=Spec.ECDSA_DISABLED + written,
                storage={1: 1, 2: int(ending == "stop"), 3: 1},
            ),
        },
    )


@pytest.mark.with_all_contract_creating_tx_types
@pytest.mark.parametrize("deposit", ["succeeds", "fails"])
def test_creation_transaction_writes_the_pending_delegation(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    tx_type: int,
    deposit: str,
) -> None:
    """
    Write the indicator, for no gas, when the top-level frame is a
    creation whose initcode called the account, and drop it when that
    creation fails to deposit its code after the initcode ran.
    """
    wallet = pre.deploy_contract(code=PROBE)
    new_delegate = pre.deploy_contract(code=Op.STOP)
    account = pre.fund_eoa(delegation=wallet)
    if deposit == "succeeds":
        first_byte = 0x00
    elif deposit == "fails":
        # Code starting with 0xEF is rejected (EIP-3541).
        first_byte = 0xEF
    else:
        raise ValueError(deposit)
    initcode = (
        Op.MSTORE(0, new_delegate, new_memory_size=32)
        + Op.POP(
            Op.CALL(
                gas=100_000,
                address=account,
                args_size=32,
                address_warm=False,
                delegated_address=True,
                delegated_address_warm=False,
            )
        )
        + Op.MSTORE8(0, first_byte)
        + Op.RETURN(0, 1, code_deposit_size=1)
    )
    expected_receipt = None
    if deposit == "succeeds":
        gas_used = (
            fork.transaction_intrinsic_cost_calculator()(
                calldata=initcode,
                contract_creation=True,
                return_cost_deducted_prior_execution=True,
            )
            + initcode.gas_cost(fork)
            + PROBE.gas_cost(fork)
            + fork.transaction_top_frame_state_gas(contract_creation=True)
        )
        expected_receipt = TransactionReceipt(gas_used=gas_used)
    tx = Transaction(
        ty=tx_type,
        sender=pre.fund_eoa(),
        to=None,
        data=initcode,
        gas_limit=1_000_000,
        expected_receipt=expected_receipt,
    )
    created = tx.created_contract
    post: dict[Address, Account | None]
    if deposit == "succeeds":
        post = {
            account: Account(code=Spec.ECDSA_DISABLED + new_delegate),
            created: Account(code=Op.STOP),
        }
    elif deposit == "fails":
        post = {
            account: Account(code=Spec.ECDSA_ENABLED + wallet, storage={}),
            created: Account.NONEXISTENT,
        }
    state_test(pre=pre, tx=tx, post=post)


@pytest.mark.with_all_create_opcodes
def test_a_disabled_account_creates_from_its_own_nonce(
    blockchain_test: BlockchainTestFiller, pre: Alloc, create_opcode: Op
) -> None:
    """
    Create a contract from the delegate code of an account with an
    ECDSA-disabled indicator at the address its own nonce gives, and
    increment that nonce.
    """
    initcode = Op.RETURN(0, 1)
    creator = pre.deploy_contract(
        code=Op.MSTORE(0, Op.CALLDATALOAD(0))
        + Op.SSTORE(2, create_opcode(value=0, offset=0, size=len(initcode)))
    )
    wallet = pre.deploy_contract(code=WALLET)
    account = pre.fund_eoa(delegation=wallet)
    relayer = pre.fund_eoa()
    created = compute_create_address(
        address=account,
        nonce=account.nonce,
        initcode=initcode,
        opcode=create_opcode,
    )
    txs = [
        disable_ecdsa(relayer, account, creator),
        Transaction(
            sender=relayer,
            to=account,
            data=bytes(initcode).ljust(32, b"\0"),
            gas_limit=1_000_000,
        ),
    ]
    blockchain_test(
        pre=pre,
        blocks=[Block(txs=txs)],
        post={
            account: Account(
                code=Spec.ECDSA_DISABLED + creator,
                nonce=int(account.nonce) + 1,
                storage={1: 1, 2: created},
            ),
            created: Account(code=Op.STOP, nonce=1),
        },
    )
