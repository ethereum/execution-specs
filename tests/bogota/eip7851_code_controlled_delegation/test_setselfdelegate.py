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
    Block,
    BlockchainTestFiller,
    Bytecode,
    Bytes,
    CodeGasMeasure,
    Conditional,
    Fork,
    Frame,
    FrameFlag,
    Hash,
    Op,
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
    account's code hash later in the same transaction sees the old
    indicator. Bits above the address in the stack item are ignored.
    """
    wallet = pre.deploy_contract(code=WALLET)
    new_delegate = pre.deploy_contract(code=Op.STOP)
    account = pre.fund_eoa(delegation=wallet)
    storage = Storage()
    caller = pre.deploy_contract(
        code=Op.MSTORE(0, Op.CALLDATALOAD(0))
        + Op.SSTORE(
            storage.store_next(1), Op.CALL(address=account, args_size=32)
        )
        + Op.SSTORE(
            storage.store_next(Bytes(Spec.ECDSA_ENABLED + wallet).keccak256()),
            Op.EXTCODEHASH(account),
        )
    )
    tx = Transaction(
        sender=pre.fund_eoa(),
        to=caller,
        data=Hash(high_bits + new_delegate, left_padding=True),
        gas_limit=500_000,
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
    call: Op,
    target: Address,
    target_code: Bytecode | bytes,
    delegate: str,
) -> None:
    """
    Fill a test in which `call` to `target` runs `PROBE` and halts,
    leaving `target_code` in the account.
    """
    storage = Storage()
    caller = pre.deploy_contract(
        code=Op.MSTORE(0, Op.CALLDATALOAD(0))
        + Op.SSTORE(
            storage.store_next(0, "call fails"),
            call(gas=100_000, address=target, args_size=32),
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
    state_test: StateTestFiller, pre: Alloc, call_opcode: Op, delegate: str
) -> None:
    """
    Halt in regular code, where the account running it holds no
    delegation, also for the zero address.
    """
    probe = pre.deploy_contract(code=PROBE)
    call_that_halts(state_test, pre, call_opcode, probe, PROBE, delegate)


@pytest.mark.parametrize("delegate", ["a_contract", "zero_address"])
def test_halts_in_a_static_call(
    state_test: StateTestFiller, pre: Alloc, delegate: str
) -> None:
    """
    Halt in a static call of a delegated account, also for the zero
    address.
    """
    probe = pre.deploy_contract(code=PROBE)
    account = pre.fund_eoa(delegation=probe)
    indicator = Spec.ECDSA_ENABLED + probe
    call_that_halts(
        state_test, pre, Op.STATICCALL, account, indicator, delegate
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
def test_gas_cost(
    blockchain_test: BlockchainTestFiller, pre: Alloc, fork: Fork, shape: str
) -> None:
    """
    Charge the instruction's fixed cost on every execution of it. Slot 2
    shows the shape was reached where the final code does not.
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
    wallet = pre.deploy_contract(code=measured)
    account = pre.fund_eoa(delegation=wallet)
    new_delegate = pre.deploy_contract(code=Op.STOP)
    relayer = pre.fund_eoa()
    txs = []
    if shape == "already_disabled":
        # Only the wallet the account is disabled to writes slot 2.
        disabled_to = pre.deploy_contract(code=Op.SSTORE(2, 1) + measured)
        reached = 1
        txs.append(disable_ecdsa(relayer, account, disabled_to))
    argument = bytes(new_delegate)
    if shape == "zero_address":
        argument = b""
    elif shape == "current_delegate":
        argument = bytes(wallet)
    txs.append(
        Transaction(
            sender=relayer,
            to=account,
            data=Hash(argument, left_padding=True),
            gas_limit=500_000,
        )
    )
    if shape == "zero_address":
        code = Spec.ECDSA_ENABLED + wallet
    else:
        code = Spec.ECDSA_DISABLED + argument
    blockchain_test(
        pre=pre,
        blocks=[Block(txs=txs)],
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
    gas_costs = fork.gas_costs()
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
        access = gas_costs.WARM_ACCESS
    else:
        access_list = []
        access = gas_costs.COLD_ACCOUNT_ACCESS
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
