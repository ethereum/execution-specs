"""
Tests of `SETSELFDELEGATE` and the ECDSA-disabled delegation of
[EIP-7851: Code-Controlled EOA Delegation](https://eips.ethereum.org/EIPS/eip-7851).
"""

from typing import Type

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
    DelegationDesignation,
    FeeSystemContractRequest,
    Fork,
    Frame,
    FrameFlag,
    FrameOutcome,
    FrameReceipt,
    FrameStatus,
    GasConsumer,
    Hash,
    Header,
    Initcode,
    Op,
    RecipientType,
    StateTestFiller,
    Storage,
    SystemCallPhase,
    Transaction,
    TransactionException,
    TransactionReceipt,
    TransactionType,
    compute_create_address,
)

from .spec import ref_spec_7851

REFERENCE_SPEC_GIT_PATH = ref_spec_7851.git_path
REFERENCE_SPEC_VERSION = ref_spec_7851.version

pytestmark = pytest.mark.valid_from("EIP7851")

WALLET = (
    Op.SSTORE(1, 1) + Op.SETSELFDELEGATE(Op.CALLDATALOAD(0)) + Op.SSTORE(1, 2)
)
"""
Delegate code that sets slot 1 to 1 and runs the instruction. It would
set slot 1 to 2 if code after the instruction ran.
"""

WALLET_UNDONE = BalAccountExpectation(
    storage_reads=[1], storage_changes=[], code_changes=[]
)
"""
The account's access-list entry after `WALLET` ran there and its writes
were undone: the store to slot 1 leaves only a read.
"""


PROBE = Op.SETSELFDELEGATE(Op.CALLDATALOAD(0))
"""Code that only runs the instruction, so a failed call means it halted."""

ENDINGS = {"stop": Op.STOP, "revert": Op.REVERT(0, 0), "halt": Op.INVALID}
"""How a frame that encloses the instruction's frame ends."""


def runs_code_in_the_callers_context(call_opcode: Op) -> bool:
    """Tell whether `call_opcode` runs its callee's code as the caller."""
    return call_opcode in (Op.DELEGATECALL, Op.CALLCODE)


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
    )


def call_then_end(
    pre: Alloc,
    target: Address,
    ending: str | Bytecode,
    *,
    reads_the_return_data: bool = False,
) -> Address:
    """
    Deploy a contract that calls `target` with the first word of its own
    calldata and then ends as `ending`, a key of `ENDINGS` or code. If
    that call fails, or with `reads_the_return_data` if the first word it
    returns is zero, it sets slot 0 and stops instead, so a failed
    instruction cannot pass for an ending that discards the indicator.
    """
    if isinstance(ending, str):
        ending = ENDINGS[ending]
    if reads_the_return_data:
        ran = Op.POP(
            Op.CALL(
                gas=500_000,
                address=target,
                args_size=32,
                ret_offset=32,
                ret_size=32,
            )
        ) + Op.MLOAD(32)
    else:
        ran = Op.CALL(gas=500_000, address=target, args_size=32)
    return pre.deploy_contract(
        code=Op.MSTORE(0, Op.CALLDATALOAD(0))
        # Not all the gas: a halt burns what the call was given.
        + Conditional(condition=ran, if_true=ending, if_false=Op.SSTORE(0, 1))
    )


def reentrant_wallet(after_the_write: Bytecode) -> Bytecode:
    """
    Return delegate code that, called from another account, calls back
    into its own account, which runs `WALLET` with the same first word,
    and then runs `after_the_write`, or sets slot 0 if that call failed.
    """
    return Conditional(
        condition=Op.EQ(Op.CALLER, Op.ADDRESS),
        if_true=WALLET,
        if_false=Op.MSTORE(0, Op.CALLDATALOAD(0))
        + Conditional(
            # Not all the gas: a halt burns what the call was given.
            condition=Op.CALL(gas=500_000, address=Op.ADDRESS, args_size=32),
            if_true=after_the_write,
            if_false=Op.SSTORE(0, 1),
        ),
    )


@pytest.mark.parametrize("high_bits", [b"", b"\xff" * 12])
def test_disables_ecdsa_when_the_transaction_ends(
    state_test: StateTestFiller, pre: Alloc, high_bits: bytes
) -> None:
    """
    Write `0xef0101 || delegate` when the transaction's frame ends: the
    caller's reads of the account's code right after the call still see
    the old indicator, and the post-state holds the new one. Bits above
    the address in the stack item are ignored.
    """
    wallet = pre.deploy_contract(code=WALLET)
    new_delegate = pre.deploy_contract(code=Op.STOP)
    account = pre.fund_eoa(delegation=wallet)
    old_indicator = DelegationDesignation.ECDSA_ENABLED.designate(wallet)
    new_indicator = DelegationDesignation.ECDSA_DISABLED.designate(
        new_delegate
    )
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
    )
    state_test(
        pre=pre,
        tx=tx,
        post={
            caller: Account(storage=storage),
            account: Account(code=new_indicator, storage={1: 1}),
        },
    )


@pytest.mark.with_all_call_opcodes(
    selector=lambda call_opcode: call_opcode != Op.STATICCALL
)
def test_ends_the_frame(
    state_test: StateTestFiller, pre: Alloc, call_opcode: Op
) -> None:
    """
    End the frame that runs the instruction as `RETURN` with no data
    would: no code after it runs, and the code that made the call goes
    on with success and empty return data. Under `DELEGATECALL` and
    `CALLCODE` the instruction records the calling account's indicator.
    """
    new_delegate = pre.deploy_contract(code=Op.STOP)
    new_indicator = DelegationDesignation.ECDSA_DISABLED.designate(
        new_delegate
    )
    # Leaves return data that the instruction's empty return replaces.
    returner = pre.deploy_contract(code=Op.RETURN(0, 32))
    # Slot 0x10 would be 2, and the call would return data, if code after
    # the instruction ran. The child's own call leaves return data too, so
    # the instruction cannot pass it on as its output.
    child_slot = 0x10
    runs_it = (
        Op.SSTORE(child_slot, 1)
        + Op.POP(Op.CALL(address=returner))
        + Op.SETSELFDELEGATE(new_delegate)
        + Op.SSTORE(child_slot, 2)
        + Op.RETURN(0, 32)
    )
    storage = Storage()

    def parent(child: Address) -> Bytecode:
        return (
            Op.POP(Op.CALL(address=returner))
            + Op.SSTORE(
                storage.store_next(32, "return data before"),
                Op.RETURNDATASIZE,
            )
            + Op.SSTORE(
                storage.store_next(1, "call succeeds"),
                call_opcode(address=child),
            )
            + Op.SSTORE(
                storage.store_next(0, "return data after"),
                Op.RETURNDATASIZE,
            )
            + Op.SSTORE(storage.store_next(1, "reached"), 1)
        )

    if call_opcode == Op.CALL:
        child: Address = pre.fund_eoa(
            delegation=pre.deploy_contract(code=runs_it)
        )
        to = pre.deploy_contract(code=parent(child))
        post = {
            to: Account(storage=storage),
            child: Account(code=new_indicator, storage={child_slot: 1}),
        }
    elif call_opcode in (Op.DELEGATECALL, Op.CALLCODE):
        child = pre.deploy_contract(code=runs_it)
        to = pre.fund_eoa(delegation=pre.deploy_contract(code=parent(child)))
        storage[child_slot] = 1
        post = {
            to: Account(code=new_indicator, storage=storage),
            child: Account(code=runs_it, storage={}),
        }
    else:
        raise ValueError(call_opcode)
    # It ends the frame as `RETURN` does, which emits no log.
    tx = Transaction(
        sender=pre.fund_eoa(),
        to=to,
        expected_receipt=TransactionReceipt(logs=[]),
    )
    state_test(pre=pre, tx=tx, post=post)


def call_that_halts(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    call: Op,
    target: Address,
    target_code: Bytecode | bytes,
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
    tx = Transaction(
        sender=pre.fund_eoa(),
        to=caller,
        data=Hash(pre.deploy_contract(code=Op.STOP), left_padding=True),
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
def test_halts_without_a_delegation(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    call_opcode: Op,
) -> None:
    """
    Halt in regular code, where the account running it holds no
    delegation.
    """
    probe = pre.deploy_contract(code=PROBE)
    call_that_halts(
        state_test,
        pre,
        fork,
        call_opcode,
        probe,
        PROBE,
        target_delegated=False,
    )


@pytest.mark.with_all_call_opcodes(selector=runs_code_in_the_callers_context)
def test_halts_in_a_contract_that_runs_delegated_code(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    call_opcode: Op,
) -> None:
    """
    Halt in a contract that runs a delegated account's code in its own
    context: the contract holds no delegation, though the account whose
    code it borrows does.
    """
    probe = pre.deploy_contract(code=PROBE)
    account = pre.fund_eoa(delegation=probe)
    indicator = DelegationDesignation.ECDSA_ENABLED.designate(probe)
    call_that_halts(
        state_test,
        pre,
        fork,
        call_opcode,
        account,
        indicator,
        target_delegated=True,
    )


def test_halts_in_a_static_call(
    state_test: StateTestFiller, pre: Alloc, fork: Fork
) -> None:
    """Halt in a static call of a delegated account."""
    probe = pre.deploy_contract(code=PROBE)
    account = pre.fund_eoa(delegation=probe)
    indicator = DelegationDesignation.ECDSA_ENABLED.designate(probe)
    call_that_halts(
        state_test,
        pre,
        fork,
        Op.STATICCALL,
        account,
        indicator,
        target_delegated=True,
    )


def test_halts_on_an_empty_stack(
    state_test: StateTestFiller, pre: Alloc, fork: Fork
) -> None:
    """Halt in a delegated account when the stack holds no argument."""
    wallet = pre.deploy_contract(code=Op.SETSELFDELEGATE)
    account = pre.fund_eoa(delegation=wallet)
    indicator = DelegationDesignation.ECDSA_ENABLED.designate(wallet)
    call_that_halts(
        state_test,
        pre,
        fork,
        Op.CALL,
        account,
        indicator,
        target_delegated=True,
    )


@pytest.mark.parametrize("ending", ["stop", "revert", "halt"])
@pytest.mark.parametrize("depth", ["sub_call", "transaction"])
def test_a_failed_enclosing_frame_discards_the_indicator(
    state_test: StateTestFiller, pre: Alloc, depth: str, ending: str
) -> None:
    """
    Discard the recorded indicator when a frame enclosing the
    instruction's frame reverts or halts after the call returned, a
    sub-call the transaction survives or the transaction's own frame, and
    write it when that frame stops. The wallet's store undone with it
    stays in the block access list as a read, which shows the account
    ran.
    """
    wallet = pre.deploy_contract(code=WALLET)
    new_delegate = pre.deploy_contract(code=Op.STOP)
    account = pre.fund_eoa(delegation=wallet)
    enclosing = call_then_end(pre, account, ending)
    post = {enclosing: Account(storage={})}
    if depth == "sub_call":
        storage = Storage()
        caller = pre.deploy_contract(
            code=Op.MSTORE(0, Op.CALLDATALOAD(0))
            + Op.SSTORE(
                storage.store_next(
                    int(ending == "stop"), "enclosing frame succeeds"
                ),
                # Not all the gas: a halt burns what the call was given.
                Op.CALL(gas=1_000_000, address=enclosing, args_size=32),
            )
            + Op.SSTORE(storage.store_next(1, "reached"), 1)
        )
        to = caller
        post[caller] = Account(storage=storage)
    elif depth == "transaction":
        to = enclosing
    else:
        raise ValueError(depth)
    tx = Transaction(
        sender=pre.fund_eoa(),
        to=to,
        data=Hash(new_delegate, left_padding=True),
    )
    if ending == "stop":
        written = DelegationDesignation.ECDSA_DISABLED.designate(new_delegate)
        post[account] = Account(code=written, storage={1: 1})
        accessed = BalAccountExpectation(
            code_changes=[
                BalCodeChange(block_access_index=1, new_code=written)
            ]
        )
    elif ending in ("revert", "halt"):
        post[account] = Account(
            code=DelegationDesignation.ECDSA_ENABLED.designate(wallet),
            storage={},
        )
        accessed = WALLET_UNDONE
    else:
        raise ValueError(ending)
    state_test(
        pre=pre,
        tx=tx,
        post=post,
        expected_block_access_list=BlockAccessListExpectation(
            account_expectations={account: accessed, new_delegate: None}
        ),
    )


@pytest.mark.parametrize(
    "ending", ["the_instruction", "stop", "revert", "halt"]
)
@pytest.mark.parametrize("mode", ["sender", "default"])
def test_the_next_frame_sees_the_write_unless_the_frame_fails(
    state_test: StateTestFiller, pre: Alloc, mode: str, ending: str
) -> None:
    """
    Write the indicator for the next frame of a frame transaction when
    the instruction ends the frame, or when it ran in a call back into
    the frame's target and the frame then stops, and discard it when the
    frame then reverts or halts. The wallet's store undone with it stays
    in the block access list as a read, which shows the account ran.
    """
    if ending == "the_instruction":
        wallet = pre.deploy_contract(code=WALLET)
    else:
        wallet = pre.deploy_contract(code=reentrant_wallet(ENDINGS[ending]))
    new_delegate = pre.deploy_contract(code=Op.STOP)
    account = pre.fund_eoa(delegation=wallet)
    relayer = pre.fund_eoa()
    observer = pre.deploy_contract(code=Op.SSTORE(0, Op.EXTCODEHASH(account)))
    # More than the wallet's call back takes, so that its witness can be
    # written if the call fails.
    budget = {"gas_limit": 1_000_000, "state_gas_limit": 500_000}
    if mode == "sender":
        build = Frame.sender
    elif mode == "default":
        build = Frame.default
    else:
        raise ValueError(mode)
    first = build(
        target=account, data=Hash(new_delegate, left_padding=True), **budget
    )
    tx = Transaction(
        sender=relayer,
        frames=[
            Frame.proof(relayer),
            Frame.verify(gas_limit=60_000),
            first,
            Frame.sender(target=observer, **budget),
        ],
    )
    access_list = None
    if ending in ("the_instruction", "stop"):
        code = DelegationDesignation.ECDSA_DISABLED.designate(new_delegate)
        storage = {1: 1}
    elif ending in ("revert", "halt"):
        code = DelegationDesignation.ECDSA_ENABLED.designate(wallet)
        storage = {}
        access_list = BlockAccessListExpectation(
            account_expectations={account: WALLET_UNDONE}
        )
    else:
        raise ValueError(ending)
    state_test(
        pre=pre,
        tx=tx,
        post={
            account: Account(code=code, storage=storage),
            observer: Account(storage={0: Bytes(code).keccak256()}),
        },
        expected_block_access_list=access_list,
    )


def test_the_next_frame_sees_every_write_of_a_frame(
    state_test: StateTestFiller, pre: Alloc
) -> None:
    """
    Keep for the next frame of a frame transaction the write of each
    account that ran the instruction in a frame, the frame's target and
    an account that the target called alike.
    """
    new_delegate = pre.deploy_contract(code=Op.STOP)
    other_delegate = pre.deploy_contract(code=Op.STOP)
    other = pre.fund_eoa(delegation=pre.deploy_contract(code=PROBE))
    # Calls `other` with the second word, then runs the instruction with
    # the first.
    wallet = pre.deploy_contract(
        code=Op.MSTORE(0, Op.CALLDATALOAD(32))
        + Op.POP(Op.CALL(address=other, args_size=32))
        + Op.SETSELFDELEGATE(Op.CALLDATALOAD(0))
    )
    account = pre.fund_eoa(delegation=wallet)
    relayer = pre.fund_eoa()
    observer = pre.deploy_contract(
        code=Op.SSTORE(0, Op.EXTCODEHASH(account))
        + Op.SSTORE(1, Op.EXTCODEHASH(other))
    )
    budget = {"gas_limit": 200_000, "state_gas_limit": 200_000}
    tx = Transaction(
        sender=relayer,
        frames=[
            Frame.proof(relayer),
            Frame.verify(gas_limit=60_000),
            Frame.sender(
                target=account,
                data=Hash(new_delegate, left_padding=True)
                + Hash(other_delegate, left_padding=True),
                **budget,
            ),
            Frame.sender(target=observer, **budget),
        ],
    )
    account_code = DelegationDesignation.ECDSA_DISABLED.designate(new_delegate)
    other_code = DelegationDesignation.ECDSA_DISABLED.designate(other_delegate)
    state_test(
        pre=pre,
        tx=tx,
        post={
            account: Account(code=account_code),
            other: Account(code=other_code),
            observer: Account(
                storage={
                    0: Bytes(account_code).keccak256(),
                    1: Bytes(other_code).keccak256(),
                }
            ),
        },
    )


def test_a_frame_follows_the_old_indicator_until_it_ends(
    state_test: StateTestFiller, pre: Alloc
) -> None:
    """
    Keep the account's indicator for the rest of the frame of a frame
    transaction in which the account ran the instruction: the code that
    called it reads the old indicator and its further call runs the old
    delegate, and the next frame reads the new indicator.
    """
    wallet = pre.deploy_contract(code=WALLET)
    new_delegate = pre.deploy_contract(code=Op.SSTORE(2, 1))
    account = pre.fund_eoa(delegation=wallet)
    relayer = pre.fund_eoa()
    old_indicator = DelegationDesignation.ECDSA_ENABLED.designate(wallet)
    new_indicator = DelegationDesignation.ECDSA_DISABLED.designate(
        new_delegate
    )
    storage = Storage()
    caller = pre.deploy_contract(
        code=Op.MSTORE(0, new_delegate)
        + Op.SSTORE(
            storage.store_next(1, "records"),
            Op.CALL(address=account, args_size=32),
        )
        + Op.SSTORE(
            storage.store_next(Bytes(old_indicator).keccak256(), "old"),
            Op.EXTCODEHASH(account),
        )
        # The old delegate runs and records the same indicator again; the
        # new one would set slot 2.
        + Op.SSTORE(
            storage.store_next(1, "runs the old delegate"),
            Op.CALL(address=account, args_size=32),
        )
    )
    observer = pre.deploy_contract(code=Op.SSTORE(0, Op.EXTCODEHASH(account)))
    budget = {"gas_limit": 500_000, "state_gas_limit": 500_000}
    tx = Transaction(
        sender=relayer,
        frames=[
            Frame.proof(relayer),
            Frame.verify(gas_limit=60_000),
            Frame.sender(target=caller, **budget),
            Frame.sender(target=observer, **budget),
        ],
    )
    state_test(
        pre=pre,
        tx=tx,
        post={
            caller: Account(storage=storage),
            account: Account(code=new_indicator, storage={1: 1}),
            observer: Account(storage={0: Bytes(new_indicator).keccak256()}),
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
    transaction of the account is invalid. The frame approves only if
    the instruction's call succeeds, as it does without the instruction.
    """
    new_delegate = pre.deploy_contract(code=Op.STOP)
    if runs_it:
        runner = pre.deploy_contract(code=Op.SETSELFDELEGATE(new_delegate))
        error = TransactionException.TYPE_6_INVALID_FRAME_EXECUTION
        recorded = 0
    else:
        runner = pre.deploy_contract(code=Op.STOP)
        error = None
        recorded = 1
    # The instruction ends its frame, so it runs in a call of its own and
    # the approval follows that call.
    wallet = pre.deploy_contract(
        code=Conditional(
            condition=Op.DELEGATECALL(address=runner),
            if_true=Op.APPROVE(
                0, 0, FrameFlag.APPROVE_EXECUTION | FrameFlag.APPROVE_PAYMENT
            ),
            if_false=Op.STOP,
        )
    )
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
            account: Account(
                code=DelegationDesignation.ECDSA_ENABLED.designate(wallet)
            ),
            recorder: Account(storage={0: recorded}),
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
                code=DelegationDesignation.ECDSA_DISABLED.designate(
                    new_delegate
                ),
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
        if_true=WALLET,
        if_false=Op.MSTORE(0, Op.CALLDATALOAD(32))
        + Op.SSTORE(
            2,
            # Not all the gas: a halt burns what the call was given.
            call(gas=500_000, address=Op.CALLDATALOAD(0), args_size=32),
        )
        + Op.SSTORE(3, 1),
    )


@pytest.mark.with_all_delegation_designations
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
@pytest.mark.with_all_call_opcodes(selector=runs_code_in_the_callers_context)
def test_any_code_in_the_account_context_runs_the_instruction(
    state_test: StateTestFiller,
    pre: Alloc,
    call_opcode: Op,
    reached: str,
    delegation_designation: DelegationDesignation,
) -> None:
    """
    Redelegate from any code the account runs through `call_opcode`: its
    delegate, itself, other code, or other code one call deeper. The
    instruction acts on the execution-context address, whatever code
    runs there, and halts that code for the zero address.
    """
    wallet = pre.deploy_contract(code=batching_wallet(call_opcode))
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
                condition=call_opcode(gas=Op.GAS, address=probe, args_size=32),
                if_true=Op.STOP,
                if_false=Op.REVERT(0, 0),
            )
        )
    tx = Transaction(
        sender=pre.fund_eoa(),
        to=account,
        data=Hash(target, left_padding=True)
        + Hash(argument, left_padding=True),
    )
    # The wallet sets slot 1 where its own code ran the instruction.
    slot_1 = 0
    if reached in ("the_delegate", "the_account"):
        slot_1 = 1
    if redelegates:
        code = DelegationDesignation.ECDSA_DISABLED.designate(new_delegate)
    else:
        code = delegation_designation.designate(wallet)
    # Slot 2 holds the result of the call that ran the instruction.
    after = Account(code=code, storage={1: slot_1, 2: int(redelegates), 3: 1})
    state_test(pre=pre, tx=tx, post={account: after})


@pytest.mark.with_all_call_opcodes(selector=runs_code_in_the_callers_context)
def test_other_code_runs_it_in_a_frame_transaction(
    state_test: StateTestFiller, pre: Alloc, call_opcode: Op
) -> None:
    """
    Redelegate from other code the account runs through `call_opcode`
    when a frame of a frame transaction calls it, and keep the write when
    that frame ends.
    """
    wallet = pre.deploy_contract(code=batching_wallet(call_opcode))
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
        code=DelegationDesignation.ECDSA_DISABLED.designate(new_delegate),
        storage={2: 1, 3: 1},
    )
    state_test(pre=pre, tx=tx, post={account: after})


@pytest.mark.with_all_call_opcodes(selector=runs_code_in_the_callers_context)
def test_redelegates_the_account_that_runs_another_delegated_account(
    state_test: StateTestFiller, pre: Alloc, call_opcode: Op
) -> None:
    """
    Redelegate the account whose context the code runs in when a delegated
    account runs the code of another delegated account through
    `DELEGATECALL` or `CALLCODE`, and leave the account whose delegation
    the call followed as it was.
    """
    wallet = pre.deploy_contract(code=batching_wallet(call_opcode))
    other_wallet = pre.deploy_contract(code=PROBE)
    new_delegate = pre.deploy_contract(code=Op.STOP)
    account = pre.fund_eoa(delegation=wallet)
    other = pre.fund_eoa(delegation=other_wallet)
    tx = Transaction(
        sender=pre.fund_eoa(),
        to=account,
        data=Hash(other, left_padding=True)
        + Hash(new_delegate, left_padding=True),
    )
    state_test(
        pre=pre,
        tx=tx,
        post={
            account: Account(
                code=DelegationDesignation.ECDSA_DISABLED.designate(
                    new_delegate
                ),
                storage={2: 1, 3: 1},
            ),
            other: Account(
                code=DelegationDesignation.ECDSA_ENABLED.designate(
                    other_wallet
                )
            ),
        },
    )


def test_an_unchanged_indicator_still_ends_the_frame(
    blockchain_test: BlockchainTestFiller, pre: Alloc
) -> None:
    """
    End the frame successfully with empty return data, keeping its earlier
    writes, when run with the delegate the account already names: in a
    second call of the transaction that first recorded it, and in later
    transactions, through a caller and as the top-level call.
    """
    returner = pre.deploy_contract(code=Op.RETURN(0, 32))
    # Each run adds one to slot 1. Slot 2 is set only if code after the
    # instruction runs. The wallet's own call leaves return data, so the
    # instruction cannot pass it on as its output.
    wallet = pre.deploy_contract(
        code=Op.SSTORE(1, Op.ADD(Op.SLOAD(1), 1))
        + Op.POP(Op.CALL(address=returner))
        + Op.SETSELFDELEGATE(Op.CALLDATALOAD(0))
        + Op.SSTORE(2, 1)
    )
    account = pre.fund_eoa(delegation=wallet)
    relayer = pre.fund_eoa()

    def caller(calls: int) -> tuple[Address, Storage]:
        """Deploy code that calls the account and records each outcome."""
        storage = Storage()
        code = Op.MSTORE(0, Op.CALLDATALOAD(0))
        for _ in range(calls):
            code += Op.SSTORE(
                storage.store_next(1, "call succeeds"),
                Op.CALL(address=account, args_size=32),
            ) + Op.SSTORE(
                storage.store_next(0, "call returns no data"),
                Op.RETURNDATASIZE,
            )
        return pre.deploy_contract(code, storage=storage.canary()), storage

    # The first call of the first transaction records the indicator.
    twice, twice_storage = caller(2)
    once, once_storage = caller(1)
    txs = [
        disable_ecdsa(relayer, twice, wallet),
        disable_ecdsa(relayer, once, wallet),
        disable_ecdsa(relayer, account, wallet),
    ]
    blockchain_test(
        pre=pre,
        blocks=[Block(txs=txs)],
        post={
            twice: Account(storage=twice_storage),
            once: Account(storage=once_storage),
            account: Account(
                code=DelegationDesignation.ECDSA_DISABLED.designate(wallet),
                storage={1: 4},
            ),
        },
    )


@pytest.mark.with_all_delegation_designations
@pytest.mark.parametrize(
    "delegate",
    [
        "a_contract",
        "zero_address",
        "zero_address_under_high_bits",
        "no_account",
        "key_only_account",
        "delegated_account",
        "the_account_itself",
        # One of each family; the with_all_* tests below run the whole
        # families.
        "a_precompile",
        "a_protocol_verifier",
    ],
)
def test_accepts_any_delegate_but_the_zero_address(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
    fork: Fork,
    delegate: str,
    delegation_designation: DelegationDesignation,
) -> None:
    """
    Write any delegate but the zero address unchecked, one with no code
    to run, a delegated account and the account itself included, from
    either designation. A call to the account in a later transaction
    follows the new indicator: it runs a contract's code, runs nothing for
    an address without code, and halts on a delegate that holds an
    indicator. The zero address halts the instruction and keeps the
    account's indicator.
    """
    wallet = pre.deploy_contract(code=WALLET)
    account = pre.fund_eoa(delegation=wallet)
    relayer = pre.fund_eoa()
    txs = []
    post: dict[Address, Account | None] = {}
    high_bits = b""
    account_storage = {}
    # Whether the later call to the account succeeds.
    later_call_succeeds = True
    if delegate == "a_contract":
        argument = pre.deploy_contract(code=Op.SSTORE(2, 1))
        account_storage[2] = 1
    elif delegate == "zero_address":
        argument = Address(0)
    elif delegate == "zero_address_under_high_bits":
        argument = Address(0)
        high_bits = b"\xff" * 12
    elif delegate == "no_account":
        argument = pre.fund_eoa(amount=0)
        post[argument] = Account.NONEXISTENT
    elif delegate == "key_only_account":
        argument = pre.fund_eoa()
    elif delegate == "delegated_account":
        # It holds the same designation as the account.
        argument = pre.fund_eoa(delegation=wallet)
        post[argument] = Account(code=delegation_designation.designate(wallet))
        later_call_succeeds = False
    elif delegate == "the_account_itself":
        argument = account
        later_call_succeeds = False
    elif delegate == "a_precompile":
        argument = Address(fork.precompiles()[0])
    elif delegate == "a_protocol_verifier":
        argument = Address(fork.protocol_verifiers()[0])
    else:
        raise ValueError(delegate)
    halts = argument == Address(0)
    if halts:
        # The later call runs the wallet, which halts again.
        later_call_succeeds = False
    data = Hash(high_bits + argument, left_padding=True)
    storage = Storage()
    caller = pre.deploy_contract(
        code=Op.MSTORE(0, Op.CALLDATALOAD(0))
        + Op.SSTORE(
            storage.store_next(not halts, "call result"),
            # Not all the gas: a halt burns what the call was given.
            Op.CALL(gas=500_000, address=account, args_size=32),
        )
        + Op.SSTORE(storage.store_next(1, "reached"), 1)
    )
    later_storage = Storage()
    # The same word: the wallet, if it ran, would record it again and
    # succeed, so only following the new indicator makes this call halt.
    later_caller = pre.deploy_contract(
        code=Op.MSTORE(0, Op.CALLDATALOAD(0))
        + Op.SSTORE(
            later_storage.store_next(later_call_succeeds, "later call"),
            Op.CALL(gas=500_000, address=account, args_size=32),
        )
        + Op.SSTORE(later_storage.store_next(1, "reached"), 1)
    )
    txs.append(Transaction(sender=relayer, to=caller, data=data))
    txs.append(Transaction(sender=relayer, to=later_caller, data=data))
    if halts:
        # A transaction to the account halts the same way and burns
        # its gas. The same gas lets a second account record a delegate
        # the instruction accepts, so the halting one reaches it too.
        given = 1_000_000
        control = pre.fund_eoa(delegation=wallet)
        accepted = pre.deploy_contract(code=Op.STOP)
        txs.append(
            Transaction(
                sender=relayer,
                to=control,
                data=Hash(accepted, left_padding=True),
                gas_limit=given,
            )
        )
        post[control] = Account(
            code=DelegationDesignation.ECDSA_DISABLED.designate(accepted),
            storage={1: 1},
        )
        txs.append(
            Transaction(
                sender=relayer,
                to=account,
                data=data,
                gas_limit=given,
                expected_receipt=TransactionReceipt(gas_used=given),
            )
        )
        code = delegation_designation.designate(wallet)
    else:
        code = DelegationDesignation.ECDSA_DISABLED.designate(argument)
    post[caller] = Account(storage=storage)
    post[later_caller] = Account(storage=later_storage)
    # The wallet sets slot 1 when the instruction does not halt.
    if not halts:
        account_storage[1] = 1
    post[account] = Account(code=code, storage=account_storage)
    blockchain_test(pre=pre, blocks=[Block(txs=txs)], post=post)


def redelegate_to_an_address_without_code(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
    fork: Fork,
    delegate: Address,
    delegate_warm: bool,
) -> None:
    """
    Fill a test in which the account writes `delegate`, an address that
    holds no code, and a call to the account in a later transaction runs
    nothing: it succeeds, returns no data and costs no more than the
    call.
    """
    wallet = pre.deploy_contract(code=WALLET)
    account = pre.fund_eoa(delegation=wallet)
    later = Op.CALL(
        gas=100_000,
        address=account,
        address_warm=False,
        delegated_address=True,
        delegated_address_warm=delegate_warm,
    )
    storage = Storage()
    caller = pre.deploy_contract(
        code=CodeGasMeasure(
            code=later,
            extra_stack_items=1,
            sstore_key=storage.store_next(
                later.gas_cost(fork), "later call runs nothing"
            ),
        )
        + Op.SSTORE(
            storage.store_next(0, "later call returns nothing"),
            Op.RETURNDATASIZE,
        )
        + Op.SSTORE(
            storage.store_next(1, "later call succeeds"),
            Op.CALL(address=account),
        )
    )
    sender = pre.fund_eoa()
    blockchain_test(
        pre=pre,
        blocks=[
            Block(
                txs=[
                    disable_ecdsa(sender, account, delegate),
                    Transaction(sender=sender, to=caller),
                ]
            )
        ],
        post={
            caller: Account(storage=storage),
            account: Account(
                code=DelegationDesignation.ECDSA_DISABLED.designate(delegate),
                storage={1: 1},
            ),
        },
    )


@pytest.mark.with_all_precompiles
def test_accepts_a_precompile_delegate(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
    fork: Fork,
    precompile: int,
) -> None:
    """
    Write a delegate that is a precompile, whose code a call to the
    account does not run.
    """
    redelegate_to_an_address_without_code(
        blockchain_test, pre, fork, Address(precompile), delegate_warm=True
    )


@pytest.mark.with_all_protocol_verifiers
def test_accepts_a_protocol_verifier_delegate(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
    fork: Fork,
    protocol_verifier: Address,
) -> None:
    """
    Write a delegate that is a protocol verifier, which a call to the
    account does not run.
    """
    redelegate_to_an_address_without_code(
        blockchain_test, pre, fork, protocol_verifier, delegate_warm=False
    )


@pytest.mark.with_all_create_opcodes
@pytest.mark.parametrize("self_destructs", [False, True])
def test_accepts_a_delegate_created_in_the_transaction(
    state_test: StateTestFiller,
    pre: Alloc,
    create_opcode: Op,
    self_destructs: bool,
) -> None:
    """
    Write a delegate created earlier in the same transaction, also one
    that then self-destructs, which EIP-6780 lets delete its account in
    the transaction that created it.
    """
    wallet = pre.deploy_contract(code=WALLET)
    account = pre.fund_eoa(delegation=wallet)
    deployed = Op.SELFDESTRUCT(Op.CALLER)
    initcode = Initcode(deploy_code=deployed)
    storage = Storage()
    factory_code = (
        Op.CALLDATACOPY(0, 0, Op.CALLDATASIZE)
        + Op.MSTORE(0, create_opcode(value=0, offset=0, size=Op.CALLDATASIZE))
        + Op.SSTORE(
            storage.store_next(1, "call succeeds"),
            Op.CALL(address=account, args_size=32),
        )
    )
    if self_destructs:
        factory_code += Op.SSTORE(
            storage.store_next(1, "delegate self-destructs"),
            Op.CALL(address=Op.MLOAD(0)),
        )
    factory = pre.deploy_contract(code=factory_code)
    created = compute_create_address(
        address=factory, nonce=1, initcode=initcode, opcode=create_opcode
    )
    post: dict[Address, Account | None] = {
        factory: Account(storage=storage),
        account: Account(
            code=DelegationDesignation.ECDSA_DISABLED.designate(created),
            storage={1: 1},
        ),
    }
    if self_destructs:
        post[created] = Account.NONEXISTENT
    else:
        post[created] = Account(code=deployed)
    tx = Transaction(sender=pre.fund_eoa(), to=factory, data=initcode)
    state_test(pre=pre, tx=tx, post=post)


@pytest.mark.parametrize(
    "shape",
    [
        "cold_delegate",
        "warm_delegate",
        "current_delegate",
        "already_disabled",
        "unchanged_indicator",
        "unchanged_after_an_earlier_transaction",
        "second_in_the_transaction",
        "unchanged_in_the_transaction",
        "back_to_the_code_in_the_transaction",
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
    Charge the access, plus the write unless the indicator is the pending
    one, or the code if none is pending, as regular gas only, with and
    without a state gas reservoir.
    """
    unchanged = shape in (
        "unchanged_indicator",
        "unchanged_after_an_earlier_transaction",
        "unchanged_in_the_transaction",
    )
    runs_twice = shape in (
        "second_in_the_transaction",
        "unchanged_in_the_transaction",
        "back_to_the_code_in_the_transaction",
    )
    runs_it = Op.SETSELFDELEGATE(
        Op.CALLDATALOAD(0), indicator_unchanged=unchanged
    )
    # The first of two runs always changes the indicator.
    first_run = Op.SETSELFDELEGATE(Op.CALLDATALOAD(0))
    wallet = pre.deploy_contract(code=runs_it)
    new_delegate = pre.deploy_contract(code=Op.STOP)
    relayer = pre.fund_eoa()
    txs = []
    earlier_regular_gas = 0
    if shape in ("already_disabled", "unchanged_after_an_earlier_transaction"):
        account = pre.fund_eoa(delegation=pre.deploy_contract(code=PROBE))
        earlier = disable_ecdsa(relayer, account, wallet)
        earlier_regular_gas = (
            fork.transaction_intrinsic_cost_calculator()(
                calldata=earlier.data,
                return_cost_deducted_prior_execution=True,
            )
            + fork.transaction_top_frame_execution_gas(
                recipient_type=RecipientType.DELEGATION_7702
            )
            + PROBE.gas_cost(fork)
        )
        earlier.expected_receipt = TransactionReceipt(
            gas_used=earlier_regular_gas
        )
        txs.append(earlier)
    elif shape in (
        "unchanged_indicator",
        "back_to_the_code_in_the_transaction",
    ):
        account = pre.fund_eoa(
            delegation=wallet,
            delegation_designation=DelegationDesignation.ECDSA_DISABLED,
        )
    elif shape in (
        "cold_delegate",
        "warm_delegate",
        "current_delegate",
        "second_in_the_transaction",
        "unchanged_in_the_transaction",
    ):
        account = pre.fund_eoa(delegation=wallet)
    else:
        raise ValueError(shape)
    argument = new_delegate
    if shape in (
        "current_delegate",
        "unchanged_indicator",
        "unchanged_after_an_earlier_transaction",
        "unchanged_in_the_transaction",
        "back_to_the_code_in_the_transaction",
    ):
        argument = wallet
    # The delegate the call loads is cold unless an earlier call loaded
    # it: the instruction does not warm the one it names. Until the write,
    # every call loads the account's original delegate.
    calls_the_account = Op.CALL(
        gas=100_000,
        address=account,
        args_size=32,
        address_warm=runs_twice,
        delegated_address=True,
        delegated_address_warm=runs_twice,
    )
    caller_code: Bytecode = Bytecode()
    earlier_runs = Bytecode()
    if shape == "warm_delegate":
        caller_code = Op.POP(Op.BALANCE(argument))
    elif runs_twice:
        if shape in (
            "second_in_the_transaction",
            "back_to_the_code_in_the_transaction",
        ):
            first_argument = pre.deploy_contract(code=Op.STOP)
        elif shape == "unchanged_in_the_transaction":
            first_argument = wallet
        else:
            raise ValueError(shape)
        caller_code = Op.MSTORE(
            0, first_argument, new_memory_size=32
        ) + Op.POP(
            Op.CALL(
                gas=100_000,
                address=account,
                args_size=32,
                address_warm=False,
                delegated_address=True,
                delegated_address_warm=False,
            )
        )
        earlier_runs = first_run
    if runs_twice:
        caller_code += Op.MSTORE(0, argument)
    else:
        caller_code += Op.MSTORE(0, argument, new_memory_size=32)
    # The call's result goes to slot 1, through transient storage so that
    # keeping it adds no state gas to the measurement.
    caller_code += CodeGasMeasure(
        code=Op.TSTORE(0, calls_the_account), sstore_key=0
    ) + Op.SSTORE(1, Op.TLOAD(0))
    caller = pre.deploy_contract(code=caller_code)
    gas_used = (
        fork.transaction_intrinsic_cost_calculator()(
            return_cost_deducted_prior_execution=True
        )
        + caller_code.gas_cost(fork)
        + earlier_runs.gas_cost(fork)
        + runs_it.gas_cost(fork)
    )
    expected_receipt = TransactionReceipt(gas_used=gas_used)
    state_gas = caller_code.state_cost(fork)
    if gas == "no_reservoir":
        # Any state gas spills into the gas the measurement reads.
        tx = Transaction(
            sender=relayer, to=caller, expected_receipt=expected_receipt
        )
    elif gas == "state_gas_reservoir":
        # A reservoir for the storage writes: a cost charged as state gas
        # is drawn from it and not measured.
        tx = Transaction(
            sender=relayer,
            to=caller,
            state_gas_reservoir=state_gas,
            expected_receipt=expected_receipt,
        )
    else:
        raise ValueError(gas)
    txs.append(tx)
    # The header takes the larger of the block's regular and state gas.
    # The caller's two storage writes make it the state gas.
    assert earlier_regular_gas + gas_used - state_gas < state_gas
    blockchain_test(
        pre=pre,
        blocks=[Block(txs=txs, header_verify=Header(gas_used=state_gas))],
        post={
            caller: Account(
                storage={
                    0: Op.TSTORE(0, calls_the_account).gas_cost(fork)
                    + runs_it.gas_cost(fork),
                    1: 1,
                },
            ),
            account: Account(
                code=DelegationDesignation.ECDSA_DISABLED.designate(argument)
            ),
        },
    )


@pytest.mark.parametrize("ending", ["revert", "halt"])
@pytest.mark.parametrize("again", ["the_discarded_one", "the_code"])
def test_a_discarded_indicator_is_not_pending(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    again: str,
    ending: str,
) -> None:
    """
    Compare the next instruction with the account's code, not with an
    indicator that an enclosing frame's revert or halt discarded: naming
    the discarded delegate again is charged the write, and naming the one
    the code holds is not.
    """
    runs_it = Op.SETSELFDELEGATE(Op.CALLDATALOAD(0))
    wallet = pre.deploy_contract(code=runs_it)
    discarded = pre.deploy_contract(code=Op.STOP)
    if again == "the_discarded_one":
        account = pre.fund_eoa(delegation=wallet)
        argument = discarded
        unchanged = False
    elif again == "the_code":
        account = pre.fund_eoa(
            delegation=wallet,
            delegation_designation=DelegationDesignation.ECDSA_DISABLED,
        )
        argument = wallet
        unchanged = True
    else:
        raise ValueError(again)
    # More than the halting frame's call takes, so that its witness can be
    # written if the call fails.
    inner_gas = 1_000_000
    if ending == "revert":
        records = Op.CALL(
            gas=100_000,
            address=account,
            args_size=32,
            address_warm=False,
            delegated_address=True,
            delegated_address_warm=False,
        )
        inner_code = (
            Op.MSTORE(0, Op.CALLDATALOAD(0), new_memory_size=32)
            + Op.MSTORE(0, records)
            + Op.REVERT(0, 0)
        )
        inner = pre.deploy_contract(code=inner_code)
        # The write is charged as the indicator is recorded and stays
        # spent when the revert discards it.
        inner_cost = inner_code.gas_cost(fork) + runs_it.gas_cost(fork)
    elif ending == "halt":
        inner = call_then_end(pre, account, ending)
        # A halt burns all the gas the call was given.
        inner_cost = inner_gas
    else:
        raise ValueError(ending)
    calls_inner = Op.CALL(
        gas=inner_gas, address=inner, args_size=32, address_warm=False
    )
    # The failed inner frame also undoes its accesses, so the account and
    # its delegate are cold again.
    measured = Op.CALL(
        gas=100_000,
        address=account,
        args_size=32,
        address_warm=False,
        delegated_address=True,
        delegated_address_warm=False,
    )
    storage = Storage()
    caller = pre.deploy_contract(
        code=Op.MSTORE(0, discarded)
        # The exact cost shows the inner frame was charged the write and
        # then reverted or halted.
        + CodeGasMeasure(
            code=calls_inner,
            extra_stack_items=1,
            sstore_key=storage.store_next(
                calls_inner.gas_cost(fork) + inner_cost, "inner frame cost"
            ),
        )
        + Op.MSTORE(0, argument)
        + CodeGasMeasure(
            code=measured,
            extra_stack_items=1,
            sstore_key=storage.store_next(
                measured.gas_cost(fork)
                + Op.SETSELFDELEGATE(
                    Op.CALLDATALOAD(0), indicator_unchanged=unchanged
                ).gas_cost(fork),
                "instruction cost",
            ),
        )
    )
    state_test(
        pre=pre,
        tx=Transaction(sender=pre.fund_eoa(), to=caller),
        post={
            caller: Account(storage=storage),
            inner: Account(storage={}),
            account: Account(
                code=DelegationDesignation.ECDSA_DISABLED.designate(argument)
            ),
        },
    )


def ends_with_the_call_result(
    target: Address,
    end: Op,
    *,
    warm: bool = False,
    delegated: bool = True,
    call_opcode: Op = Op.CALL,
    first_word: Address | None = None,
) -> Bytecode:
    """
    Return code that calls `target` with `first_word`, by default its own
    first word, and ends, through `end`, with the call's success flag as
    its output.
    """
    word: Address | Bytecode = Op.CALLDATALOAD(0)
    if first_word is not None:
        word = first_word
    return (
        Op.MSTORE(0, word, new_memory_size=32)
        + Op.MSTORE(
            0,
            call_opcode(
                gas=100_000,
                address=target,
                args_size=32,
                address_warm=warm,
                delegated_address=delegated,
                delegated_address_warm=warm and delegated,
            ),
        )
        + end(0, 32)
    )


def ends_with_the_return_data(target: Address, end: Op, gas: int) -> Bytecode:
    """
    Return code that calls `target` with its own first word and ends,
    through `end`, with the first word of the call's return data, or with
    its own first word where the call returns less.
    """
    return (
        Op.MSTORE(0, Op.CALLDATALOAD(0), new_memory_size=32)
        + Op.POP(
            Op.CALL(
                gas=gas,
                address=target,
                args_size=32,
                ret_size=32,
                address_warm=False,
            )
        )
        + end(0, 32)
    )


def halt(fork: Fork, ending: str) -> Bytecode:
    """Return code that halts the frame running it as `ending` names."""
    if ending == "invalid":
        return Op.INVALID
    elif ending == "out_of_gas":
        return GasConsumer.out_of_gas(fork)
    elif ending == "the_instruction_halts":
        # The instruction halts for the zero address.
        return Op.SETSELFDELEGATE(0)
    else:
        raise ValueError(ending)


@pytest.mark.parametrize("ending", ["revert", "invalid"])
@pytest.mark.parametrize("frame", ["a_call", "initcode"])
def test_a_discarded_indicator_still_costs_its_write_gas_in_the_transaction(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    frame: str,
    ending: str,
) -> None:
    """
    Charge the write gas of an indicator that the transaction's own frame,
    a call or initcode, discards when it reverts or halts: none of it is
    returned.
    """
    runs_it = Op.SETSELFDELEGATE(Op.CALLDATALOAD(0))
    wallet = pre.deploy_contract(code=runs_it)
    new_delegate = pre.deploy_contract(code=Op.STOP)
    account = pre.fund_eoa(delegation=wallet)
    gas_limit = None
    if ending == "revert":
        code = ends_with_the_call_result(
            account, Op.REVERT, first_word=new_delegate
        )
    elif ending == "invalid":
        # If the call fails, the transaction stops short of its gas limit.
        code = Op.MSTORE(0, new_delegate) + Conditional(
            condition=Op.CALL(gas=100_000, address=account, args_size=32),
            if_true=halt(fork, ending),
            if_false=Op.STOP,
        )
        # A halt consumes the transaction's whole gas limit. The write
        # charge burns with the rest, so the case shows that no gas comes
        # back, not that the write was charged.
        gas_limit = gas_used = 2_000_000
    else:
        raise ValueError(ending)
    post: dict[Address, Account | None] = {
        account: Account(
            code=DelegationDesignation.ECDSA_ENABLED.designate(wallet)
        ),
    }
    if frame == "a_call":
        tx = Transaction(
            sender=pre.fund_eoa(),
            to=pre.deploy_contract(code=code),
            gas_limit=gas_limit,
        )
        intrinsic = fork.transaction_intrinsic_cost_calculator()(
            return_cost_deducted_prior_execution=True
        )
    elif frame == "initcode":
        tx = Transaction(
            sender=pre.fund_eoa(),
            to=None,
            data=code,
            gas_limit=gas_limit,
        )
        post[tx.created_contract] = Account.NONEXISTENT
        intrinsic = fork.transaction_intrinsic_cost_calculator()(
            calldata=code,
            contract_creation=True,
            return_cost_deducted_prior_execution=True,
        )
    else:
        raise ValueError(frame)
    if ending == "revert":
        gas_used = intrinsic + code.gas_cost(fork) + runs_it.gas_cost(fork)
    tx.expected_receipt = TransactionReceipt(gas_used=gas_used)
    state_test(pre=pre, tx=tx, post=post)


@pytest.mark.with_all_call_opcodes(selector=runs_code_in_the_callers_context)
@pytest.mark.parametrize(
    "ending", ["revert", "invalid", "out_of_gas", "the_instruction_halts"]
)
def test_a_discarded_indicator_still_costs_its_write_gas_in_the_account_frame(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    call_opcode: Op,
    ending: str,
) -> None:
    """
    Charge the write gas of an indicator that the account's own frame
    discards after running the instruction in its own context: none of it
    is returned.
    """
    runs_it = Op.SETSELFDELEGATE(Op.CALLDATALOAD(0))
    runner = pre.deploy_contract(code=runs_it)
    new_delegate = pre.deploy_contract(code=Op.STOP)
    # More than the account's own call takes, so that it can set slot 0
    # if that call fails.
    account_gas = 1_000_000
    witness: dict[int, int] = {}
    if ending == "revert":
        wallet_code = ends_with_the_call_result(
            runner, Op.REVERT, delegated=False, call_opcode=call_opcode
        )
        below = wallet_code.gas_cost(fork) + runs_it.gas_cost(fork)
        witness = {0: 1}
    elif ending in ("invalid", "out_of_gas", "the_instruction_halts"):
        wallet_code = Op.MSTORE(0, Op.CALLDATALOAD(0)) + Conditional(
            condition=call_opcode(gas=100_000, address=runner, args_size=32),
            if_true=halt(fork, ending),
            if_false=Op.SSTORE(0, 1),
        )
        # A halt burns all the gas the call was given. The write charge burns
        # with the rest, so the case shows that no gas comes back, not
        # that the write was charged.
        below = account_gas
    else:
        raise ValueError(ending)
    wallet = pre.deploy_contract(code=wallet_code)
    account = pre.fund_eoa(delegation=wallet)
    caller_code = Op.MSTORE(0, new_delegate, new_memory_size=32) + Op.POP(
        Op.CALL(
            gas=account_gas,
            address=account,
            args_size=32,
            ret_size=32,
            address_warm=False,
            delegated_address=True,
            delegated_address_warm=False,
        )
    )
    if ending == "revert":
        # The account's revert data is the result of its own call.
        caller_code += Op.SSTORE(
            0, Op.MLOAD(0), key_warm=False, original_value=0, new_value=1
        )
    caller = pre.deploy_contract(code=caller_code)
    gas_used = (
        fork.transaction_intrinsic_cost_calculator()(
            return_cost_deducted_prior_execution=True
        )
        + caller_code.gas_cost(fork)
        + below
    )
    state_test(
        pre=pre,
        tx=Transaction(
            sender=pre.fund_eoa(),
            to=caller,
            expected_receipt=TransactionReceipt(gas_used=gas_used),
        ),
        post={
            caller: Account(storage=witness),
            account: Account(
                code=DelegationDesignation.ECDSA_ENABLED.designate(wallet),
                storage={},
            ),
        },
    )


@pytest.mark.with_all_call_opcodes(
    selector=lambda call_opcode: call_opcode != Op.STATICCALL
)
@pytest.mark.parametrize("earlier", ["none", "a_recorded_indicator"])
@pytest.mark.parametrize("ending", ["revert", "invalid", "out_of_gas"])
@pytest.mark.parametrize(
    "site", ["a_call", "two_frames_above_the_instruction", "a_nested_call"]
)
def test_a_discarded_indicator_still_costs_its_write_gas(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    call_opcode: Op,
    site: str,
    ending: str,
    earlier: str,
) -> None:
    """
    Charge the transaction the write gas of an indicator that a reverting
    or halting call discards: none of it is returned or refunded, wherever
    the discarding frame is, whatever opcode reached it and whether or not
    an earlier indicator is pending again.
    """
    runs_it = Op.SETSELFDELEGATE(Op.CALLDATALOAD(0))
    wallet = pre.deploy_contract(code=runs_it)
    new_delegate = pre.deploy_contract(code=Op.STOP)
    account = pre.fund_eoa(delegation=wallet)
    post: dict[Address, Account | None] = {}
    if earlier == "none":
        earlier_record = Bytecode()
        earlier_cost = 0
        final_code = DelegationDesignation.ECDSA_ENABLED.designate(wallet)
    elif earlier == "a_recorded_indicator":
        # The caller records an indicator first, which the discard leaves
        # pending, and which leaves the account and its delegate warm.
        first_delegate = pre.deploy_contract(code=Op.STOP)
        earlier_record = Op.MSTORE(
            0, first_delegate, new_memory_size=32
        ) + Op.POP(
            Op.CALL(
                gas=100_000,
                address=account,
                args_size=32,
                address_warm=False,
                delegated_address=True,
                delegated_address_warm=False,
            )
        )
        earlier_cost = runs_it.gas_cost(fork)
        final_code = DelegationDesignation.ECDSA_DISABLED.designate(
            first_delegate
        )
    else:
        raise ValueError(earlier)
    warm = earlier == "a_recorded_indicator"
    # The frame that calls the account, and the cost below that call.
    reaches_it: Address
    if site in ("a_call", "a_nested_call"):
        reaches_it = account
        below_it = runs_it.gas_cost(fork)
    elif site == "two_frames_above_the_instruction":
        middle_code = ends_with_the_call_result(account, Op.RETURN, warm=warm)
        reaches_it = pre.deploy_contract(code=middle_code)
        below_it = middle_code.gas_cost(fork) + runs_it.gas_cost(fork)
    else:
        raise ValueError(site)
    # More than the halting frame's call takes, so that its witness can be
    # written if the call fails.
    discarder_gas = 1_000_000
    if ending == "revert":
        if reaches_it == account:
            discarder_code = ends_with_the_call_result(
                account, Op.REVERT, warm=warm
            )
        else:
            discarder_code = ends_with_the_return_data(
                reaches_it, Op.REVERT, 200_000
            )
        discarder = pre.deploy_contract(code=discarder_code)
        discarder_cost = discarder_code.gas_cost(fork) + below_it
    elif ending in ("invalid", "out_of_gas"):
        # In the two-frames site, the middle frame succeeds either way and
        # returns the result of its call into the account.
        discarder = call_then_end(
            pre,
            reaches_it,
            halt(fork, ending),
            reads_the_return_data=reaches_it != account,
        )
        post[discarder] = Account(storage={})
        # A halt burns all the gas the call was given. The write charge burns
        # with the rest, so the case shows that no gas comes back, not
        # that the write was charged.
        discarder_cost = discarder_gas
    else:
        raise ValueError(ending)
    if site == "a_nested_call":
        forwarder_code = ends_with_the_return_data(
            discarder, Op.RETURN, discarder_gas
        )
        target = pre.deploy_contract(code=forwarder_code)
        target_gas = 2 * discarder_gas
        below = forwarder_code.gas_cost(fork) + discarder_cost
    elif site in ("a_call", "two_frames_above_the_instruction"):
        target = discarder
        target_gas = discarder_gas
        below = discarder_cost
    else:
        raise ValueError(site)
    caller_code = (
        earlier_record
        + Op.MSTORE(0, new_delegate, new_memory_size=0 if warm else 32)
        + Op.POP(
            call_opcode(
                gas=target_gas,
                address=target,
                args_size=32,
                ret_size=32,
                address_warm=False,
            )
        )
    )
    witness: dict[int, int] = {}
    if ending == "revert":
        # The discarding frame's revert data is the result of the call
        # into the account, passed up through every frame above it.
        caller_code += Op.SSTORE(
            0, Op.MLOAD(0), key_warm=False, original_value=0, new_value=1
        )
        witness = {0: 1}
    caller = pre.deploy_contract(code=caller_code)
    post[caller] = Account(storage=witness)
    post[account] = Account(code=final_code)
    gas_used = (
        fork.transaction_intrinsic_cost_calculator()(
            return_cost_deducted_prior_execution=True
        )
        + caller_code.gas_cost(fork)
        + earlier_cost
        + below
    )
    state_test(
        pre=pre,
        tx=Transaction(
            sender=pre.fund_eoa(),
            to=caller,
            expected_receipt=TransactionReceipt(gas_used=gas_used),
        ),
        post=post,
    )


def test_one_failure_still_costs_the_write_gas_of_every_indicator_it_discards(
    state_test: StateTestFiller, pre: Alloc, fork: Fork
) -> None:
    """
    Charge the write gas of the indicators that two accounts recorded
    below one reverting frame, and leave both accounts' code as it was.
    """
    runs_it = Op.SETSELFDELEGATE(Op.CALLDATALOAD(0))
    wallet = pre.deploy_contract(code=runs_it)
    new_delegate = pre.deploy_contract(code=Op.STOP)
    first = pre.fund_eoa(delegation=wallet)
    second = pre.fund_eoa(delegation=wallet)
    discarder_code = (
        Op.MSTORE(0, Op.CALLDATALOAD(0), new_memory_size=32)
        + Op.MSTORE(
            32,
            Op.CALL(
                gas=100_000,
                address=first,
                args_size=32,
                address_warm=False,
                delegated_address=True,
                delegated_address_warm=False,
            ),
            new_memory_size=64,
            old_memory_size=32,
        )
        + Op.MSTORE(
            0,
            Op.AND(
                Op.MLOAD(32),
                Op.CALL(
                    gas=100_000,
                    address=second,
                    args_size=32,
                    address_warm=False,
                    delegated_address=True,
                    # The first call warmed the delegate they share.
                    delegated_address_warm=True,
                ),
            ),
        )
        + Op.REVERT(0, 32)
    )
    discarder = pre.deploy_contract(code=discarder_code)
    caller_code = (
        Op.MSTORE(0, new_delegate, new_memory_size=32)
        + Op.POP(
            Op.CALL(
                gas=1_000_000,
                address=discarder,
                args_size=32,
                ret_size=32,
                address_warm=False,
            )
        )
        # The revert data is 1 only if both accounts ran the instruction.
        + Op.SSTORE(
            0, Op.MLOAD(0), key_warm=False, original_value=0, new_value=1
        )
    )
    caller = pre.deploy_contract(code=caller_code)
    gas_used = (
        fork.transaction_intrinsic_cost_calculator()(
            return_cost_deducted_prior_execution=True
        )
        + caller_code.gas_cost(fork)
        + discarder_code.gas_cost(fork)
        + 2 * runs_it.gas_cost(fork)
    )
    unchanged = DelegationDesignation.ECDSA_ENABLED.designate(wallet)
    state_test(
        pre=pre,
        tx=Transaction(
            sender=pre.fund_eoa(),
            to=caller,
            expected_receipt=TransactionReceipt(gas_used=gas_used),
        ),
        post={
            caller: Account(storage={0: 1}),
            first: Account(code=unchanged),
            second: Account(code=unchanged),
        },
    )


@pytest.mark.parametrize(
    "failure", ["the_frame_reverts", "the_frame_halts", "its_batch_unrolls"]
)
def test_a_failed_frame_still_costs_the_write_gas(
    state_test: StateTestFiller, pre: Alloc, fork: Fork, failure: str
) -> None:
    """
    Charge the write gas of an indicator that a frame of a frame
    transaction discards, whether the frame fails after a call recorded it
    or a later frame unrolls the atomic batch that wrote it: none of it is
    returned.
    """
    runs_it = Op.SETSELFDELEGATE(Op.CALLDATALOAD(0))
    wallet = pre.deploy_contract(code=runs_it)
    new_delegate = pre.deploy_contract(code=Op.STOP)
    account = pre.fund_eoa(delegation=wallet)
    relayer = pre.fund_eoa()
    data = Hash(new_delegate, left_padding=True)
    budget = {"gas_limit": 200_000, "state_gas_limit": 200_000}
    post: dict[Address, Account | None] = {
        account: Account(
            code=DelegationDesignation.ECDSA_ENABLED.designate(wallet)
        ),
    }
    frames: list[Frame]
    if failure == "the_frame_reverts":
        discarder_code = ends_with_the_call_result(account, Op.REVERT)
        frames = [
            Frame.sender(
                target=pre.deploy_contract(code=discarder_code),
                data=data,
                execution_gas=discarder_code.execution_cost(fork)
                + runs_it.execution_cost(fork),
                outcome=FrameOutcome.REVERT,
                **budget,
            )
        ]
    elif failure == "the_frame_halts":
        discarder = call_then_end(pre, account, halt(fork, "invalid"))
        post[discarder] = Account(storage={})
        frames = [
            Frame.sender(
                target=discarder,
                data=data,
                outcome=FrameOutcome.HALT,
                # More than the call takes, so that its witness can be
                # written if the call fails.
                gas_limit=1_000_000,
                state_gas_limit=200_000,
            )
        ]
    elif failure == "its_batch_unrolls":
        frames = [
            Frame.sender(
                target=account,
                data=data,
                code=runs_it,
                delegated=True,
                flags=FrameFlag.ATOMIC_BATCH,
                outcome=FrameOutcome.UNROLLED,
                **budget,
            ),
            Frame.sender(
                target=pre.deploy_contract(code=Op.REVERT(0, 0)),
                code=Op.REVERT(0, 0),
                outcome=FrameOutcome.REVERT,
                **budget,
            ),
        ]
    else:
        raise ValueError(failure)
    tx = Transaction(
        sender=relayer,
        frames=[
            Frame.proof(relayer),
            Frame.verify(gas_limit=60_000),
            *frames,
        ],
    ).resolve_frames(fork)
    state_test(pre=pre, tx=tx, post=post)


def test_a_later_frame_pays_to_write_back_the_code_before_the_transaction(
    state_test: StateTestFiller, pre: Alloc, fork: Fork
) -> None:
    """
    Charge the write to a frame that delegates back to the indicator the
    account held before the transaction, after an earlier frame wrote
    another one: the instruction compares with the code as written.
    """
    runs_it = Op.SETSELFDELEGATE(Op.CALLDATALOAD(0))
    wallet = pre.deploy_contract(code=runs_it)
    next_wallet = pre.deploy_contract(code=runs_it)
    account = pre.fund_eoa(
        delegation=wallet,
        delegation_designation=DelegationDesignation.ECDSA_DISABLED,
    )
    relayer = pre.fund_eoa()
    budget = {"gas_limit": 200_000, "state_gas_limit": 200_000}
    tx = Transaction(
        sender=relayer,
        frames=[
            Frame.proof(relayer),
            Frame.verify(gas_limit=60_000),
            Frame.sender(
                target=account,
                data=Hash(next_wallet, left_padding=True),
                code=runs_it,
                delegated=True,
                **budget,
            ),
            Frame.sender(
                target=account,
                data=Hash(wallet, left_padding=True),
                code=runs_it,
                delegated=True,
                warm=True,
                **budget,
            ),
        ],
    ).resolve_frames(fork)
    state_test(
        pre=pre,
        tx=tx,
        post={
            account: Account(
                code=DelegationDesignation.ECDSA_DISABLED.designate(wallet)
            )
        },
    )


@pytest.mark.with_all_create_opcodes
def test_a_reverted_inner_creation_still_costs_the_write_gas(
    state_test: StateTestFiller, pre: Alloc, fork: Fork, create_opcode: Op
) -> None:
    """
    Charge the write gas of an indicator that a creation's initcode
    recorded in a call to the account and discarded by reverting: none of
    it is returned.
    """
    runs_it = Op.SETSELFDELEGATE(Op.CALLDATALOAD(0))
    wallet = pre.deploy_contract(code=runs_it)
    new_delegate = pre.deploy_contract(code=Op.STOP)
    account = pre.fund_eoa(delegation=wallet)
    initcode = ends_with_the_call_result(
        account, Op.REVERT, first_word=new_delegate
    )
    size = len(initcode)
    create = create_opcode(value=0, offset=0, size=size, init_code_size=size)
    caller_code = (
        Op.CALLDATACOPY(0, 0, size, data_size=size, new_memory_size=size)
        + Op.POP(create)
        # The revert data is the result of the call into the account.
        + Op.RETURNDATACOPY(
            0, 0, 32, data_size=32, old_memory_size=size, new_memory_size=size
        )
        + Op.SSTORE(
            0, Op.MLOAD(0), key_warm=False, original_value=0, new_value=1
        )
    )
    caller = pre.deploy_contract(code=caller_code)
    gas_used = (
        fork.transaction_intrinsic_cost_calculator()(
            calldata=bytes(initcode), return_cost_deducted_prior_execution=True
        )
        + caller_code.gas_cost(fork)
        # The failed creation refills its account's state gas (EIP-8037).
        - create.state_cost(fork)
        + initcode.gas_cost(fork)
        + runs_it.gas_cost(fork)
    )
    state_test(
        pre=pre,
        tx=Transaction(
            sender=pre.fund_eoa(),
            to=caller,
            data=bytes(initcode),
            expected_receipt=TransactionReceipt(gas_used=gas_used),
        ),
        post={
            caller: Account(storage={0: 1}),
            account: Account(
                code=DelegationDesignation.ECDSA_ENABLED.designate(wallet)
            ),
        },
    )


def measured_call(
    pre: Alloc,
    fork: Fork,
    call_opcode: Op,
    account: Address,
    delegate: Address,
    delegate_warm: bool,
) -> tuple[Transaction, Address, int]:
    """
    Return a transaction that measures a call to `account` with no gas for
    its callee, the measuring contract, and the call's cost, which is its
    accesses: `delegate` is warm from the access list or cold.
    """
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
    tx = Transaction(
        sender=pre.fund_eoa(), to=measurer, access_list=access_list
    )
    return tx, measurer, call.gas_cost(fork)


def transaction_to(
    pre: Alloc, fork: Fork, account: Address, delegate: Address, warm: bool
) -> Transaction:
    """
    Return a transaction to `account` whose receipt is its intrinsic cost
    and the access of `delegate`, warm from the access list or cold.
    """
    if warm:
        access_list = [AccessList(address=delegate, storage_keys=[])]
    else:
        access_list = []
    access = fork.transaction_top_frame_execution_gas(
        recipient_type=RecipientType.DELEGATION_7702,
        delegation_warm=warm,
    )
    intrinsic = fork.transaction_intrinsic_cost_calculator()(
        access_list=access_list
    )
    return Transaction(
        sender=pre.fund_eoa(),
        to=account,
        access_list=access_list,
        expected_receipt=TransactionReceipt(gas_used=intrinsic + access),
    )


@pytest.mark.with_all_call_opcodes
@pytest.mark.parametrize("delegate_warm", [True, False])
@pytest.mark.with_all_delegation_designations
def test_a_call_charges_the_delegate_access(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    call_opcode: Op,
    delegation_designation: DelegationDesignation,
    delegate_warm: bool,
) -> None:
    """
    Charge a call to an account with either designation the access of its
    delegate, warm from the access list or cold, as for an EIP-7702
    delegation.
    """
    delegate = pre.deploy_contract(code=Op.STOP)
    account = pre.fund_eoa(delegation=delegate)
    tx, measurer, cost = measured_call(
        pre, fork, call_opcode, account, delegate, delegate_warm
    )
    state_test(
        pre=pre,
        tx=tx,
        post={
            measurer: Account(storage={0: cost}),
            account: Account(code=delegation_designation.designate(delegate)),
        },
    )


@pytest.mark.with_all_call_opcodes
@pytest.mark.parametrize("delegate_warm", [True, False])
@pytest.mark.with_all_delegation_designations
def test_a_call_charges_the_access_of_a_delegate_written_this_block(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
    fork: Fork,
    call_opcode: Op,
    delegate_warm: bool,
) -> None:
    """
    Charge a call the access of the delegate that an earlier transaction
    of the block wrote, from either designation, not of the one the block
    started with.
    """
    wallet = pre.deploy_contract(code=WALLET)
    delegate = pre.deploy_contract(code=Op.STOP)
    account = pre.fund_eoa(delegation=wallet)
    tx, measurer, cost = measured_call(
        pre, fork, call_opcode, account, delegate, delegate_warm
    )
    blockchain_test(
        pre=pre,
        blocks=[
            Block(txs=[disable_ecdsa(pre.fund_eoa(), account, delegate), tx])
        ],
        post={
            measurer: Account(storage={0: cost}),
            account: Account(
                code=DelegationDesignation.ECDSA_DISABLED.designate(delegate)
            ),
        },
    )


@pytest.mark.parametrize("delegate_warm", [True, False])
@pytest.mark.with_all_delegation_designations
def test_a_transaction_to_the_account_charges_the_delegate_access(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    delegation_designation: DelegationDesignation,
    delegate_warm: bool,
) -> None:
    """
    Charge a transaction to an account with either designation the access
    of its delegate, warm from the access list or cold, as for an EIP-7702
    delegation.
    """
    delegate = pre.deploy_contract(code=Op.STOP)
    account = pre.fund_eoa(delegation=delegate)
    state_test(
        pre=pre,
        tx=transaction_to(pre, fork, account, delegate, delegate_warm),
        post={
            account: Account(code=delegation_designation.designate(delegate))
        },
    )


@pytest.mark.parametrize("delegate_warm", [True, False])
@pytest.mark.with_all_delegation_designations
def test_a_transaction_charges_the_access_of_a_delegate_written_this_block(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
    fork: Fork,
    delegate_warm: bool,
) -> None:
    """
    Charge a transaction to the account the access of the delegate that an
    earlier transaction of the block wrote, from either designation, not
    of the one the block started with.
    """
    wallet = pre.deploy_contract(code=WALLET)
    delegate = pre.deploy_contract(code=Op.STOP)
    account = pre.fund_eoa(delegation=wallet)
    blockchain_test(
        pre=pre,
        blocks=[
            Block(
                txs=[
                    disable_ecdsa(pre.fund_eoa(), account, delegate),
                    transaction_to(
                        pre, fork, account, delegate, delegate_warm
                    ),
                ]
            )
        ],
        post={
            account: Account(
                code=DelegationDesignation.ECDSA_DISABLED.designate(delegate)
            )
        },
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
        code = DelegationDesignation.ECDSA_DISABLED.designate(wallet)
        nonce = state_nonce = int(account.nonce)
    elif skipped_for == "wrong_nonce":
        code = DelegationDesignation.ECDSA_ENABLED.designate(wallet)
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


def test_a_skipped_authority_is_in_the_block_access_list(
    blockchain_test: BlockchainTestFiller, pre: Alloc
) -> None:
    """
    List the authority of an authorization skipped for its ECDSA-disabled
    indicator in the block access list, with no change: its account is
    loaded before its code is tested.
    """
    wallet = pre.deploy_contract(code=WALLET)
    other = pre.deploy_contract(code=Op.STOP)
    account = pre.fund_eoa(delegation=wallet)
    skipped = Transaction(
        sender=pre.fund_eoa(),
        to=other,
        authorization_list=[
            AuthorizationTuple(
                address=other, nonce=account.nonce, signer=account
            )
        ],
    )
    blockchain_test(
        pre=pre,
        blocks=[
            Block(txs=[disable_ecdsa(pre.fund_eoa(), account, wallet)]),
            Block(
                txs=[skipped],
                expected_block_access_list=BlockAccessListExpectation(
                    account_expectations={
                        account: BalAccountExpectation.empty(),
                    }
                ),
            ),
        ],
        post={
            account: Account(
                code=DelegationDesignation.ECDSA_DISABLED.designate(wallet),
                nonce=account.nonce,
                storage={1: 1},
            ),
        },
    )


@pytest.mark.pre_alloc_mutable
# EIP-4788 and EIP-2935 let a client write their storage without running
# their code, and the deposit contract is never called, so only the
# request predeploys must run code that a test substitutes.
@pytest.mark.with_all_system_contract_request_types(
    selector=lambda cls: issubclass(cls, FeeSystemContractRequest)
)
def test_a_system_call_writes_when_it_ends(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
    fork: Fork,
    request_class: Type[FeeSystemContractRequest],
) -> None:
    """
    Write the indicator that an account records in a call the protocol
    makes during block processing when that call ends: a request
    predeploy, replaced by code that calls the account, runs after the
    block's transactions, which still read the old indicator, and the
    next block reads the new one.
    """
    predeploy = request_class.system_contract_address
    assert (
        fork.system_contract_call_phases()[predeploy]
        is SystemCallPhase.AFTER_TRANSACTIONS
    )
    wallet = pre.deploy_contract(code=WALLET)
    new_delegate = pre.deploy_contract(code=Op.STOP)
    account = pre.fund_eoa(delegation=wallet)
    pre.update_account(
        predeploy,
        code=Op.MSTORE(0, new_delegate)
        + Op.POP(Op.CALL(address=account, args_size=32)),
    )
    observer = pre.deploy_contract(
        code=Op.SSTORE(Op.NUMBER, Op.EXTCODEHASH(account))
    )
    old = DelegationDesignation.ECDSA_ENABLED.designate(wallet)
    new = DelegationDesignation.ECDSA_DISABLED.designate(new_delegate)
    sender = pre.fund_eoa()
    blockchain_test(
        pre=pre,
        blocks=[
            Block(
                txs=[Transaction(sender=sender, to=observer)],
                expected_block_access_list=BlockAccessListExpectation(
                    account_expectations={
                        account: BalAccountExpectation(
                            code_changes=[
                                # After the block's one transaction.
                                BalCodeChange(
                                    block_access_index=2, new_code=new
                                )
                            ]
                        ),
                        new_delegate: None,
                    }
                ),
            ),
            Block(txs=[Transaction(sender=sender, to=observer)]),
        ],
        post={
            account: Account(code=new, storage={1: 1}),
            observer: Account(
                storage={
                    1: Bytes(old).keccak256(),
                    2: Bytes(new).keccak256(),
                }
            ),
        },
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
        creation = sum(Op.POP(Op.EXTCODESIZE(0x1000 + i)) for i in range(5))
        creation += Op.STOP
        assert len(creation) <= 32
        assert creation.gas_cost(fork) > Op.SETSELFDELEGATE.gas_cost(fork)
    elif initcode == "runs_the_instruction":
        delegate = pre.deploy_contract(code=Op.STOP)
        creation = Op.SETSELFDELEGATE(delegate)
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
            )
        )
        after = Account(
            code=DelegationDesignation.ECDSA_DISABLED.designate(last),
            nonce=account.nonce,
            storage={1: 1},
        )
    elif clear:
        after = Account(code=b"", nonce=int(account.nonce) + 1)
    else:
        after = Account(
            code=DelegationDesignation.ECDSA_ENABLED.designate(other),
            nonce=int(account.nonce) + 1,
        )
    blockchain_test(
        pre=pre,
        blocks=[Block(txs=txs)],
        post={account: after, measurer: Account(storage={0: warm})},
    )


def test_the_account_keeps_its_code_until_the_write(
    state_test: StateTestFiller, pre: Alloc
) -> None:
    """
    Keep the account's code as it was for the rest of the transaction
    after a call back into the account recorded the new indicator: the
    outer frame's `CODESIZE` and `CODECOPY` read the old delegate's code,
    `EXTCODEHASH`, `EXTCODECOPY` and `EXTCODESIZE` of its own address
    read the old indicator, and a further call into the account runs the
    old delegate, whose instruction replaces the pending indicator.
    """
    # Had the further call run the new delegate, it would set slot 8 and
    # leave its indicator in place.
    new_delegate = pre.deploy_contract(code=Op.SSTORE(8, 1))
    last_delegate = pre.deploy_contract(code=Op.STOP)
    code = reentrant_wallet(
        Op.SSTORE(2, Op.CODESIZE)
        + Op.CODECOPY(0, 0, 32)
        + Op.SSTORE(3, Op.MLOAD(0))
        + Op.SSTORE(4, Op.EXTCODEHASH(Op.ADDRESS))
        + Op.EXTCODECOPY(Op.ADDRESS, 0, 0, 32)
        + Op.SSTORE(5, Op.MLOAD(0))
        + Op.SSTORE(6, Op.EXTCODESIZE(Op.ADDRESS))
        + Op.MSTORE(0, last_delegate)
        + Op.SSTORE(7, Op.CALL(gas=Op.GAS, address=Op.ADDRESS, args_size=32))
    )
    wallet = pre.deploy_contract(code=code)
    account = pre.fund_eoa(delegation=wallet)
    old_indicator = DelegationDesignation.ECDSA_ENABLED.designate(wallet)
    tx = Transaction(
        sender=pre.fund_eoa(),
        to=account,
        data=Hash(new_delegate, left_padding=True),
    )
    state_test(
        pre=pre,
        tx=tx,
        post={
            account: Account(
                code=DelegationDesignation.ECDSA_DISABLED.designate(
                    last_delegate
                ),
                storage={
                    1: 1,
                    2: len(code),
                    3: Hash(bytes(code)[:32]),
                    4: Bytes(old_indicator).keccak256(),
                    5: Hash(old_indicator, right_padding=True),
                    6: len(old_indicator),
                    7: 1,
                },
            ),
        },
    )


@pytest.mark.with_all_call_opcodes
def test_every_call_follows_the_old_indicator_until_the_write(
    state_test: StateTestFiller, pre: Alloc, fork: Fork, call_opcode: Op
) -> None:
    """
    Run the old delegate, and charge its access, for a call to the account
    through `call_opcode` after the account recorded a new indicator in
    the same transaction.
    """
    old_marker = 0x01D
    new_marker = 0x2E
    wallet = pre.deploy_contract(
        code=Conditional(
            condition=Op.CALLDATASIZE,
            if_true=Op.SETSELFDELEGATE(Op.CALLDATALOAD(0)),
            if_false=Op.MSTORE(0, old_marker) + Op.RETURN(0, 32),
        )
    )
    new_delegate = pre.deploy_contract(
        code=Op.MSTORE(0, new_marker) + Op.RETURN(0, 32)
    )
    account = pre.fund_eoa(delegation=wallet)
    # No gas for the callee: the call costs only its accesses.
    charges_old = call_opcode(
        gas=0,
        address=account,
        address_warm=True,
        delegated_address=True,
        delegated_address_warm=True,
    )
    storage = Storage()
    caller = pre.deploy_contract(
        code=Op.MSTORE(0, new_delegate)
        + Op.SSTORE(
            storage.store_next(1, "records"),
            Op.CALL(address=account, args_size=32),
        )
        # Measured before any call runs a delegate again: the old one is
        # warm from the call that recorded, and the new one was never
        # accessed, so pricing it would cost a cold access.
        + CodeGasMeasure(
            code=charges_old,
            overhead_cost=0,
            extra_stack_items=1,
            sstore_key=storage.store_next(
                charges_old.gas_cost(fork), "old delegate's access"
            ),
        )
        + Op.SSTORE(
            storage.store_next(1, "later call succeeds"),
            call_opcode(address=account, ret_size=32),
        )
        + Op.SSTORE(
            storage.store_next(old_marker, "runs the old delegate"),
            Op.MLOAD(0),
        )
    )
    state_test(
        pre=pre,
        tx=Transaction(sender=pre.fund_eoa(), to=caller),
        post={
            caller: Account(storage=storage),
            account: Account(
                code=DelegationDesignation.ECDSA_DISABLED.designate(
                    new_delegate
                )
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
    indicator = DelegationDesignation.ECDSA_DISABLED.designate(wallet)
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
        Transaction(sender=relayer, to=observer),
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
        Transaction(sender=relayer, to=caller),
    ]
    blockchain_test(
        pre=pre,
        blocks=[Block(txs=txs)],
        post={
            caller: Account(storage=storage),
            account: Account(
                code=DelegationDesignation.ECDSA_DISABLED.designate(reporter),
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
        Transaction(sender=relayer, to=account, value=3),
    ]
    blockchain_test(
        pre=pre,
        blocks=[Block(txs=txs)],
        post={
            account: Account(
                code=DelegationDesignation.ECDSA_DISABLED.designate(recorder),
                storage={1: 1, 2: 3},
                balance_change=3,
            ),
        },
    )


@pytest.mark.with_all_call_opcodes
def test_a_delegation_to_a_disabled_account_is_not_followed(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
    fork: Fork,
    call_opcode: Op,
) -> None:
    """
    Halt a call to an account whose EIP-7702 delegation points at an
    account with an ECDSA-disabled indicator: the code that runs is the
    indicator found there, which is not followed again.
    """
    probe = pre.deploy_contract(code=PROBE)
    last = pre.deploy_contract(code=Op.STOP)
    relayer = pre.fund_eoa()
    target = pre.fund_eoa(delegation=probe)
    account = pre.fund_eoa(delegation=target)
    txs = [disable_ecdsa(relayer, target, last)]
    # Not all the gas: a halt burns what the call was given.
    given = 100_000
    measured = call_opcode(
        gas=given,
        address=account,
        address_warm=False,
        delegated_address=True,
        delegated_address_warm=False,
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
    txs.append(Transaction(sender=relayer, to=caller))
    # A transaction to the account halts the same way and burns its gas.
    txs.append(
        Transaction(
            sender=relayer,
            to=account,
            gas_limit=given,
            expected_receipt=TransactionReceipt(gas_used=given),
        )
    )
    blockchain_test(
        pre=pre,
        blocks=[Block(txs=txs)],
        post={
            caller: Account(storage=storage),
            target: Account(
                code=DelegationDesignation.ECDSA_DISABLED.designate(last)
            ),
            account: Account(
                code=DelegationDesignation.ECDSA_ENABLED.designate(target),
                storage={},
            ),
        },
    )


@pytest.mark.parametrize("delegate", ["a_contract", "key_only_account"])
def test_does_not_warm_the_delegate(
    state_test: StateTestFiller, pre: Alloc, fork: Fork, delegate: str
) -> None:
    """
    Leave the delegate out of the accessed addresses: reading its balance
    after the instruction ran costs a cold access, whether or not
    the delegate holds code.
    """
    wallet = pre.deploy_contract(code=PROBE)
    account = pre.fund_eoa(delegation=wallet)
    if delegate == "a_contract":
        argument = pre.deploy_contract(code=Op.STOP)
    elif delegate == "key_only_account":
        argument = pre.fund_eoa()
    else:
        raise ValueError(delegate)
    read = Op.BALANCE.with_metadata(address_warm=False)
    storage = Storage()
    caller = pre.deploy_contract(
        code=Op.MSTORE(0, Op.CALLDATALOAD(0))
        + Op.SSTORE(
            storage.store_next(1, "call succeeds"),
            Op.CALL(address=account, args_size=32),
        )
        + CodeGasMeasure(
            code=Op.BALANCE(Op.CALLDATALOAD(0)),
            overhead_cost=Op.CALLDATALOAD(0).gas_cost(fork),
            extra_stack_items=1,
            sstore_key=storage.store_next(read.gas_cost(fork), "balance"),
        )
    )
    state_test(
        pre=pre,
        tx=disable_ecdsa(pre.fund_eoa(), caller, argument),
        post={
            caller: Account(storage=storage),
            account: Account(
                code=DelegationDesignation.ECDSA_DISABLED.designate(argument)
            ),
        },
    )


def test_the_delegate_is_cold_in_the_next_frame(
    state_test: StateTestFiller, pre: Alloc, fork: Fork
) -> None:
    """
    Leave the delegate cold for the next frame of a frame transaction:
    reading its balance there costs a cold access.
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
            account: Account(
                code=DelegationDesignation.ECDSA_DISABLED.designate(
                    new_delegate
                )
            ),
            meter: Account(storage={1: cold}),
        },
    )


@pytest.mark.parametrize(
    "shape",
    [
        "first_disable",
        "new_delegate",
        "same_delegate",
        "away_and_back",
        "away_and_back_in_one_transaction",
        "halted",
        "reverted",
        "two_frames",
        "twice_in_one_transaction",
        "failed_batch",
    ],
)
def test_block_access_list_holds_the_write(
    blockchain_test: BlockchainTestFiller, pre: Alloc, fork: Fork, shape: str
) -> None:
    """
    Record one code change of the account, at its transaction's index,
    only when the indicator written differs from the code, and list a
    delegate that a call loads as read, never the instruction's argument.
    """
    # With a second word, calls back into the account, which runs the
    # instruction, and reverts, or sets slot 0 if that call failed.
    code = Conditional(
        condition=Op.CALLDATALOAD(32),
        if_true=Op.MSTORE(0, Op.CALLDATALOAD(0))
        + Conditional(
            condition=Op.CALL(address=Op.ADDRESS, args_size=32),
            if_true=Op.REVERT(0, 0),
            if_false=Op.SSTORE(0, 1),
        ),
        if_false=Op.SETSELFDELEGATE(Op.CALLDATALOAD(0)),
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
    read = [wallet]
    blocks = [Block(txs=[earlier])]
    post_caller: dict[Address, Account] = {}
    if shape == "first_disable":
        tx = earlier
        blocks = []
    elif shape == "new_delegate":
        tx = disable_ecdsa(relayer, account, new_delegate)
        written = new_delegate
    elif shape == "same_delegate":
        # A halt would leave the code as it was too.
        tx = Transaction(
            sender=relayer,
            to=account,
            data=Hash(wallet, left_padding=True),
            expected_receipt=TransactionReceipt(status=1),
        )
    elif shape == "away_and_back":
        # The second frame runs the code the first one delegated to.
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
                    data=Hash(wallet, left_padding=True),
                    **budget,
                ),
            ],
            expected_receipt=TransactionReceipt(
                frame_receipts=[FrameReceipt(status=FrameStatus.SUCCESS)] * 4
            ),
        )
        read.append(next_wallet)
    elif shape in (
        "away_and_back_in_one_transaction",
        "twice_in_one_transaction",
    ):
        if shape == "away_and_back_in_one_transaction":
            last = wallet
        else:
            last = new_delegate
        caller = pre.deploy_contract(
            code=Op.MSTORE(0, next_wallet)
            + Op.SSTORE(0, Op.CALL(address=account, args_size=32))
            + Op.MSTORE(0, last)
            + Op.SSTORE(1, Op.CALL(address=account, args_size=32))
        )
        tx = Transaction(sender=relayer, to=caller)
        written = last
        post_caller = {caller: Account(storage={0: 1, 1: 1})}
    elif shape == "halted":
        tx = disable_ecdsa(relayer, account, Address(0))
    elif shape == "reverted":
        tx = Transaction(
            sender=relayer,
            to=account,
            data=Hash(new_delegate, left_padding=True) + Hash(1),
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
            expected_receipt=TransactionReceipt(
                frame_receipts=[FrameReceipt(status=FrameStatus.SUCCESS)] * 4
            ),
        )
        written = new_delegate
        read.append(next_wallet)
    elif shape == "failed_batch":
        # The frame before the batch disables the key, so the earlier
        # transaction is not sent, and its sender's nonce is spent.
        blocks = []
        batcher = pre.fund_eoa()
        reverter = pre.deploy_contract(code=Op.REVERT(0, 0))
        # The receipts pin how each frame ends, not what it costs.
        tx = Transaction(
            sender=batcher,
            frames=[
                Frame.proof(batcher),
                Frame.verify(),
                Frame.sender(
                    target=account,
                    data=Hash(next_wallet, left_padding=True),
                    pin_gas=False,
                    **budget,
                ),
                Frame.sender(
                    target=account,
                    data=Hash(new_delegate, left_padding=True),
                    flags=FrameFlag.ATOMIC_BATCH,
                    outcome=FrameOutcome.UNROLLED,
                    pin_gas=False,
                    **budget,
                ),
                Frame.sender(
                    target=reverter,
                    outcome=FrameOutcome.REVERT,
                    pin_gas=False,
                    **budget,
                ),
            ],
        ).resolve_frames(fork, pin_total_gas=False)
        written = next_wallet
        read.append(next_wallet)
    else:
        raise ValueError(shape)

    not_read = {next_wallet, new_delegate, Address(0)} - set(read)
    code_changes = []
    if written != wallet or shape == "first_disable":
        code_changes.append(
            BalCodeChange(
                block_access_index=2,
                new_code=DelegationDesignation.ECDSA_DISABLED.designate(
                    written
                ),
            )
        )
    blocks.append(
        Block(
            txs=[unrelated, tx],
            expected_block_access_list=BlockAccessListExpectation(
                account_expectations={
                    account: BalAccountExpectation(
                        code_changes=code_changes, storage_changes=[]
                    ),
                    **dict.fromkeys(read, BalAccountExpectation.empty()),
                    **dict.fromkeys(not_read, None),
                }
            ),
        )
    )
    blockchain_test(
        pre=pre,
        blocks=blocks,
        post={
            account: Account(
                code=DelegationDesignation.ECDSA_DISABLED.designate(written)
            ),
            **post_caller,
        },
    )


@pytest.mark.parametrize(
    "shape", ["no_delegation", "out_of_gas", "precompile", "protocol_verifier"]
)
def test_block_access_list_omits_the_argument(
    state_test: StateTestFiller, pre: Alloc, fork: Fork, shape: str
) -> None:
    """
    Leave the instruction's argument out of the block access list, as
    the instruction never reads it: not when it writes a precompile or a
    protocol verifier as the delegate, and not when it halts for an
    account without a delegation or runs out of gas on its own cost.
    """
    probe = pre.deploy_contract(code=PROBE)
    target: Address = pre.fund_eoa(delegation=probe)
    argument = pre.deploy_contract(code=Op.STOP)
    # Not all the gas: a halt burns what the call was given.
    given = 100_000
    writes = False
    if shape == "no_delegation":
        target = probe
    elif shape == "out_of_gas":
        given = PROBE.gas_cost(fork) - 1
    elif shape == "precompile":
        argument = fork.precompiles()[0]
        writes = True
    elif shape == "protocol_verifier":
        argument = fork.protocol_verifiers()[0]
        writes = True
    else:
        raise ValueError(shape)
    storage = Storage()
    caller = pre.deploy_contract(
        code=Op.MSTORE(0, Op.CALLDATALOAD(0))
        + Op.SSTORE(
            storage.store_next(writes, "call result"),
            Op.CALL(gas=given, address=target, args_size=32),
        )
        + Op.SSTORE(storage.store_next(1, "reached"), 1)
    )
    tx = Transaction(
        sender=pre.fund_eoa(),
        to=caller,
        data=Hash(argument, left_padding=True),
    )
    state_test(
        pre=pre,
        tx=tx,
        expected_block_access_list=BlockAccessListExpectation(
            account_expectations={argument: None}
        ),
        post={caller: Account(storage=storage)},
    )


def test_accepts_a_delegate_created_in_an_earlier_frame(
    state_test: StateTestFiller, pre: Alloc
) -> None:
    """
    Write a delegate that an earlier frame of the same frame transaction
    created.
    """
    wallet = pre.deploy_contract(code=WALLET)
    account = pre.fund_eoa(delegation=wallet)
    initcode = Op.RETURN(0, 1)
    factory = pre.deploy_contract(
        code=Op.MSTORE(0, Op.CALLDATALOAD(0))
        + Op.SSTORE(0, Op.CREATE(value=0, offset=0, size=len(initcode)))
    )
    created = compute_create_address(
        address=factory, nonce=1, initcode=initcode
    )
    relayer = pre.fund_eoa()
    budget = {"gas_limit": 500_000, "state_gas_limit": 500_000}
    tx = Transaction(
        sender=relayer,
        frames=[
            Frame.proof(relayer),
            Frame.verify(gas_limit=60_000),
            Frame.sender(
                target=factory,
                data=bytes(initcode).ljust(32, b"\0"),
                **budget,
            ),
            Frame.sender(
                target=account,
                data=Hash(created, left_padding=True),
                **budget,
            ),
        ],
    )
    state_test(
        pre=pre,
        tx=tx,
        post={
            factory: Account(storage={0: created}),
            created: Account(code=Op.STOP),
            account: Account(
                code=DelegationDesignation.ECDSA_DISABLED.designate(created),
                storage={1: 1},
            ),
        },
    )


@pytest.mark.parametrize(
    "transaction", ["regular", "redelegation", "two_accounts", "frame"]
)
def test_the_write_costs_no_state_gas(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    transaction: str,
) -> None:
    """
    Charge the transaction, or the frame of a frame transaction, that
    runs the instruction for loading the account's delegate and for the
    code that runs, the instruction included, and no state gas for the
    write: the first of an account, a redelegation, or the writes of two
    accounts.
    """
    wallet = pre.deploy_contract(code=PROBE)
    new_delegate = pre.deploy_contract(code=Op.STOP)
    relayer = pre.fund_eoa()
    data = Hash(new_delegate, left_padding=True)
    intrinsic = fork.transaction_intrinsic_cost_calculator()
    cold_access = fork.transaction_top_frame_execution_gas(
        recipient_type=RecipientType.DELEGATION_7702
    )
    disabled = DelegationDesignation.ECDSA_DISABLED.designate(new_delegate)
    if transaction in ("regular", "frame"):
        account = pre.fund_eoa(delegation=wallet)
    elif transaction == "redelegation":
        account = pre.fund_eoa(
            delegation=wallet,
            delegation_designation=DelegationDesignation.ECDSA_DISABLED,
        )
    elif transaction == "two_accounts":
        fixed = Op.SETSELFDELEGATE(new_delegate)
        account = pre.fund_eoa(delegation=pre.deploy_contract(code=fixed))
        other = pre.fund_eoa(delegation=pre.deploy_contract(code=fixed))
    else:
        raise ValueError(transaction)
    post = {account: Account(code=disabled)}
    if transaction in ("regular", "redelegation"):
        gas_used = (
            intrinsic(calldata=data, return_cost_deducted_prior_execution=True)
            + cold_access
            + PROBE.gas_cost(fork)
        )
        to: Address = account
    elif transaction == "two_accounts":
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
        post[other] = Account(code=disabled)
    elif transaction == "frame":
        tx = Transaction(
            sender=relayer,
            frames=[
                Frame.proof(relayer),
                Frame.verify(gas_limit=60_000),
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
            expected_receipt=TransactionReceipt(gas_used=gas_used),
        )
    state_test(pre=pre, tx=tx, post=post)


@pytest.mark.parametrize("gas", ["its_cost", "one_less"])
@pytest.mark.parametrize(
    "shape", ["cold_delegate", "warm_delegate", "unchanged_indicator"]
)
def test_runs_out_of_gas_below_its_cost(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    gas: str,
    shape: str,
) -> None:
    """
    Run in a call given exactly the gas the instruction and its argument
    cost, the same for a cold delegate and a warm one, and halt out of
    gas in a call given one less. An account that already holds the
    indicator pays only the access.
    """
    unchanged = shape == "unchanged_indicator"
    runs_it = Op.SETSELFDELEGATE(
        Op.CALLDATALOAD(0), indicator_unchanged=unchanged
    )
    wallet = pre.deploy_contract(code=runs_it)
    if shape in ("cold_delegate", "warm_delegate"):
        new_delegate = pre.deploy_contract(code=Op.STOP)
        account = pre.fund_eoa(delegation=wallet)
        before = DelegationDesignation.ECDSA_ENABLED.designate(wallet)
    elif unchanged:
        # The argument is the delegate the call already loaded.
        new_delegate = wallet
        account = pre.fund_eoa(
            delegation=wallet,
            delegation_designation=DelegationDesignation.ECDSA_DISABLED,
        )
        before = DelegationDesignation.ECDSA_DISABLED.designate(wallet)
    else:
        raise ValueError(shape)
    warm_up = Bytecode()
    if shape == "warm_delegate":
        warm_up = Op.POP(Op.BALANCE(Op.CALLDATALOAD(0)))
    if gas == "its_cost":
        given = runs_it.gas_cost(fork)
        succeeds = 1
        code = DelegationDesignation.ECDSA_DISABLED.designate(new_delegate)
    elif gas == "one_less":
        given = runs_it.gas_cost(fork) - 1
        succeeds = 0
        code = before
    else:
        raise ValueError(gas)
    storage = Storage()
    caller = pre.deploy_contract(
        code=Op.MSTORE(0, Op.CALLDATALOAD(0))
        + warm_up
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
    applied = DelegationDesignation.ECDSA_ENABLED.designate(other)
    blockchain_test(
        pre=pre,
        blocks=[Block(txs=txs)],
        post={
            before: Account(code=applied, nonce=int(before.nonce) + 1),
            account: Account(
                code=DelegationDesignation.ECDSA_DISABLED.designate(wallet),
                nonce=account.nonce,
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
    valid when a frame enclosing the instruction's frame reverted.
    """
    wallet = pre.deploy_contract(code=WALLET)
    account = pre.fund_eoa(delegation=wallet)
    enclosing = call_then_end(pre, account, ending)
    recorder = pre.deploy_contract(code=Op.SSTORE(0, Op.CALLER))
    signed = Transaction(sender=account, to=recorder)
    access_list = None
    if ending == "stop":
        signed.error = TransactionException.SENDER_NOT_EOA
        recorded = Account(storage={})
    elif ending == "revert":
        recorded = Account(storage={0: account})
        # The wallet's store, undone with the indicator, shows the account
        # ran.
        access_list = BlockAccessListExpectation(
            account_expectations={account: WALLET_UNDONE}
        )
    else:
        raise ValueError(ending)
    blockchain_test(
        pre=pre,
        blocks=[
            Block(
                txs=[
                    disable_ecdsa(pre.fund_eoa(), enclosing, wallet),
                    signed,
                ],
                exception=signed.error,
                expected_block_access_list=access_list,
            )
        ],
        post={
            recorder: recorded,
            enclosing: Account(storage={}),
            account: Account(
                code=DelegationDesignation.ECDSA_ENABLED.designate(wallet),
                storage={},
            ),
        },
    )


def test_a_later_selfdestruct_keeps_the_written_delegation(
    blockchain_test: BlockchainTestFiller, pre: Alloc
) -> None:
    """
    Keep the written indicator when the new delegate, which a later
    transaction runs, self-destructs the account: that only moves the
    balance of an account the transaction did not create.
    """
    heir = pre.fund_eoa(amount=0)
    wallet = pre.deploy_contract(code=WALLET)
    new_delegate = pre.deploy_contract(code=Op.SELFDESTRUCT(heir))
    account = pre.fund_eoa(amount=7, delegation=wallet)
    storage = Storage()
    caller = pre.deploy_contract(
        code=Op.SSTORE(
            storage.store_next(1, "new delegate self-destructs"),
            Op.CALL(address=account),
        )
    )
    sender = pre.fund_eoa()
    txs = [
        disable_ecdsa(sender, account, new_delegate),
        Transaction(sender=sender, to=caller),
    ]
    blockchain_test(
        pre=pre,
        blocks=[Block(txs=txs)],
        post={
            caller: Account(storage=storage),
            account: Account(
                code=DelegationDesignation.ECDSA_DISABLED.designate(
                    new_delegate
                ),
                storage={1: 1},
                balance=0,
            ),
            heir: Account(balance=7),
        },
    )


def test_a_selfdestruct_after_the_record_keeps_the_pending_delegation(
    state_test: StateTestFiller, pre: Alloc
) -> None:
    """
    Write the indicator when a later call of the same transaction runs the
    old delegate, which self-destructs the account: that only moves the
    balance of an account the transaction did not create.
    """
    heir = pre.fund_eoa(amount=0)
    # With an argument it runs the instruction, and without one it
    # self-destructs.
    wallet = pre.deploy_contract(
        code=Conditional(
            condition=Op.CALLDATASIZE,
            if_true=WALLET,
            if_false=Op.SELFDESTRUCT(heir),
        )
    )
    new_delegate = pre.deploy_contract(code=Op.STOP)
    account = pre.fund_eoa(amount=7, delegation=wallet)
    storage = Storage()
    caller = pre.deploy_contract(
        code=Op.MSTORE(0, new_delegate)
        + Op.SSTORE(
            storage.store_next(1, "records"),
            Op.CALL(address=account, args_size=32),
        )
        + Op.SSTORE(
            storage.store_next(1, "old delegate self-destructs"),
            Op.CALL(address=account),
        )
    )
    state_test(
        pre=pre,
        tx=Transaction(sender=pre.fund_eoa(), to=caller),
        post={
            caller: Account(storage=storage),
            account: Account(
                code=DelegationDesignation.ECDSA_DISABLED.designate(
                    new_delegate
                ),
                storage={1: 1},
                balance=0,
            ),
            heir: Account(balance=7),
        },
    )


def test_every_account_that_runs_it_is_written(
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
    disabled = Account(
        code=DelegationDesignation.ECDSA_DISABLED.designate(new_delegate),
        storage={1: 1},
    )
    state_test(
        pre=pre,
        tx=disable_ecdsa(pre.fund_eoa(), caller, new_delegate),
        post=dict.fromkeys(accounts, disabled),
    )


@pytest.mark.parametrize("ending", ["stop", "revert", "halt", "zero_delegate"])
def test_a_failed_inner_frame_keeps_the_earlier_indicator(
    state_test: StateTestFiller, pre: Alloc, ending: str
) -> None:
    """
    Discard only the second of two indicators a transaction records when
    the frame enclosing it reverts or halts, or when the instruction
    halts on the zero address, which leaves the first one pending and
    not the account's original code. A second one that succeeds replaces
    the first. Both calls into the account load its original delegate;
    neither recorded delegate is read.
    """
    wallet = pre.deploy_contract(code=WALLET)
    first = pre.deploy_contract(code=WALLET)
    account = pre.fund_eoa(delegation=wallet)
    inner_storage = {}
    if ending == "zero_delegate":
        second = Address(0)
        inner = call_then_end(pre, account, "stop")
        # The inner frame's call into the account fails.
        inner_storage = {0: 1}
        written = first
    elif ending in ("stop", "revert", "halt"):
        second = pre.deploy_contract(code=Op.STOP)
        inner = call_then_end(pre, account, ending)
        written = second if ending == "stop" else first
    else:
        raise ValueError(ending)
    storage = Storage()
    caller = pre.deploy_contract(
        code=Op.MSTORE(0, first)
        + Op.SSTORE(
            storage.store_next(1, "first write"),
            Op.CALL(address=account, args_size=32),
        )
        + Op.MSTORE(0, second)
        + Op.SSTORE(
            storage.store_next(
                ending in ("stop", "zero_delegate"), "inner frame succeeds"
            ),
            # Not all the gas: a halt burns what the call was given.
            Op.CALL(gas=1_000_000, address=inner, args_size=32),
        )
        + Op.SSTORE(storage.store_next(1, "reached"), 1)
    )
    state_test(
        pre=pre,
        tx=Transaction(sender=pre.fund_eoa(), to=caller),
        post={
            caller: Account(storage=storage),
            inner: Account(storage=inner_storage),
            account: Account(
                code=DelegationDesignation.ECDSA_DISABLED.designate(written),
                storage={1: 1},
            ),
        },
        expected_block_access_list=BlockAccessListExpectation(
            account_expectations={first: None, second: None}
        ),
    )


@pytest.mark.with_all_contract_creating_tx_types
@pytest.mark.parametrize("deposit", ["succeeds", "fails"])
def test_creation_transaction_writes_the_delegation(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    tx_type: int,
    deposit: str,
) -> None:
    """
    Write the indicator, for no gas beyond the instruction's, when the
    top-level frame is a creation whose initcode called the account, and
    discard it when that creation then fails to deposit its code. The block
    access list shows the account was called either way.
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
    # A call that fails zeroes the first byte, so the deposit cannot fail
    # unless the account ran the instruction.
    initcode = (
        Op.MSTORE(0, new_delegate, new_memory_size=32)
        + Op.MSTORE8(
            0,
            Op.MUL(
                Op.CALL(
                    gas=100_000,
                    address=account,
                    args_size=32,
                    address_warm=False,
                    delegated_address=True,
                    delegated_address_warm=False,
                ),
                first_byte,
            ),
        )
        + Op.RETURN(0, 1, code_deposit_size=1)
    )
    gas_limit = None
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
    elif deposit == "fails":
        # A failed deposit burns the whole limit, the discarded write gas
        # included.
        gas_limit = gas_used = 1_000_000
    else:
        raise ValueError(deposit)
    tx = Transaction(
        ty=tx_type,
        sender=pre.fund_eoa(),
        to=None,
        data=initcode,
        gas_limit=gas_limit,
        expected_receipt=TransactionReceipt(gas_used=gas_used),
    )
    created = tx.created_contract
    new_indicator = DelegationDesignation.ECDSA_DISABLED.designate(
        new_delegate
    )
    post: dict[Address, Account | None]
    if deposit == "succeeds":
        post = {
            account: Account(code=new_indicator),
            created: Account(code=Op.STOP),
        }
        code_changes = [
            BalCodeChange(block_access_index=1, new_code=new_indicator)
        ]
    elif deposit == "fails":
        post = {
            account: Account(
                code=DelegationDesignation.ECDSA_ENABLED.designate(wallet),
                storage={},
            ),
            created: Account.NONEXISTENT,
        }
        code_changes = []
    state_test(
        pre=pre,
        tx=tx,
        post=post,
        expected_block_access_list=BlockAccessListExpectation(
            account_expectations={
                account: BalAccountExpectation(code_changes=code_changes)
            }
        ),
    )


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
        ),
    ]
    blockchain_test(
        pre=pre,
        blocks=[Block(txs=txs)],
        post={
            account: Account(
                code=DelegationDesignation.ECDSA_DISABLED.designate(creator),
                nonce=int(account.nonce) + 1,
                storage={1: 1, 2: created},
            ),
            created: Account(code=Op.STOP, nonce=1),
        },
    )


@pytest.mark.with_all_call_opcodes
def test_halts_in_a_call_made_under_a_static_call(
    state_test: StateTestFiller, pre: Alloc, fork: Fork, call_opcode: Op
) -> None:
    """
    Halt in a delegated account reached by a plain `CALL` from a frame
    that a `STATICCALL` entered, since the call inherits the static
    context, which costs the call all the gas it was given. Under any
    other call opcode the same path writes the indicator.
    """
    given = 100_000
    wallet = pre.deploy_contract(code=PROBE)
    new_delegate = pre.deploy_contract(code=Op.STOP)
    account = pre.fund_eoa(delegation=wallet)
    # Not all the gas: a halt burns what the call was given.
    measured = Op.CALL(
        gas=given,
        address=account,
        args_size=32,
        address_warm=False,
        delegated_address=True,
        delegated_address_warm=False,
    )
    # Returns the call's result and the gas spent between the two
    # `GAS`, as a static frame can store neither.
    inner = pre.deploy_contract(
        code=Op.MSTORE(0, Op.CALLDATALOAD(0))
        + Op.GAS
        + measured
        + Op.GAS
        + Op.SWAP1
        + Op.PUSH1(0)
        + Op.MSTORE
        + Op.SWAP1
        + Op.SUB
        + Op.PUSH1(32)
        + Op.MSTORE
        + Op.RETURN(0, 64)
    )
    halt_cost = measured.gas_cost(fork) + given + Op.GAS.gas_cost(fork)
    storage = Storage()
    if call_opcode == Op.STATICCALL:
        halts = True
        code = DelegationDesignation.ECDSA_ENABLED.designate(wallet)
    else:
        halts = False
        code = DelegationDesignation.ECDSA_DISABLED.designate(new_delegate)
    caller = pre.deploy_contract(
        code=Op.MSTORE(0, Op.CALLDATALOAD(0))
        + Op.SSTORE(
            storage.store_next(1, "outer call succeeds"),
            call_opcode(
                address=inner,
                args_size=32,
                ret_offset=0,
                ret_size=64,
            ),
        )
        + Op.SSTORE(
            storage.store_next(not halts, "call to the account succeeds"),
            Op.MLOAD(0),
        )
        + Op.SSTORE(
            storage.store_next(halts, "the call costs all it was given"),
            Op.EQ(Op.MLOAD(32), halt_cost),
        )
    )
    tx = Transaction(
        sender=pre.fund_eoa(),
        to=caller,
        data=Hash(new_delegate, left_padding=True),
    )
    state_test(
        pre=pre,
        tx=tx,
        post={
            caller: Account(storage=storage),
            account: Account(code=code),
        },
    )


@pytest.mark.with_all_create_opcodes
@pytest.mark.parametrize(
    "deposit", ["succeeds", "largest", "invalid_first_byte", "too_large"]
)
def test_a_failed_deposit_of_an_inner_creation_discards_the_indicator(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    create_opcode: Op,
    deposit: str,
) -> None:
    """
    Discard the indicator that an account recorded in a call from
    initcode when the creation then fails to deposit its code, and keep
    the one an account recorded before the creation, so the transaction
    that made it succeeds. A creation that deposits its code keeps both.
    The block access list shows the account was called either way.
    """
    wallet = pre.deploy_contract(code=PROBE)
    new_delegate = pre.deploy_contract(code=Op.STOP)
    account = pre.fund_eoa(delegation=wallet)
    earlier = pre.fund_eoa(delegation=wallet)
    first_byte = 0x00
    size = 1
    if deposit == "succeeds":
        pass
    elif deposit == "largest":
        # All but one byte's worth of the gas that code one byte too
        # large would need.
        size = fork.max_code_size()
    elif deposit == "invalid_first_byte":
        # Code that starts with 0xEF is not deposited (EIP-3541).
        first_byte = 0xEF
    elif deposit == "too_large":
        size = fork.max_code_size() + 1
    else:
        raise ValueError(deposit)
    # A call that fails makes the creation deposit one valid byte, so the
    # deposit cannot fail unless the account ran the instruction.
    called = Op.MLOAD(32)
    initcode = (
        Op.MSTORE(0, new_delegate)
        + Op.MSTORE(32, Op.CALL(gas=100_000, address=account, args_size=32))
        + Op.MSTORE8(0, Op.MUL(called, first_byte))
        + Op.RETURN(0, Op.ADD(1, Op.MUL(called, size - 1)))
    )
    factory = pre.deploy_contract(
        code=Op.CALLDATACOPY(0, 0, Op.CALLDATASIZE)
        + Op.MSTORE(0, create_opcode(value=0, offset=0, size=Op.CALLDATASIZE))
        + Op.RETURN(0, 32)
    )
    new_indicator = DelegationDesignation.ECDSA_DISABLED.designate(
        new_delegate
    )
    created = Address(0)
    after = DelegationDesignation.ECDSA_ENABLED.designate(wallet)
    code_changes = []
    if deposit in ("succeeds", "largest"):
        created = compute_create_address(
            address=factory, nonce=1, initcode=initcode, opcode=create_opcode
        )
        after = new_indicator
        code_changes = [
            BalCodeChange(block_access_index=1, new_code=new_indicator)
        ]
    storage = Storage()
    caller = pre.deploy_contract(
        code=Op.MSTORE(0, new_delegate)
        + Op.SSTORE(
            storage.store_next(1, "earlier account writes"),
            Op.CALL(address=earlier, args_size=32),
        )
        + Op.CALLDATACOPY(0, 0, Op.CALLDATASIZE)
        + Op.SSTORE(
            storage.store_next(1, "factory returns"),
            # Not all the gas: a failed deposit burns what the creation
            # was given.
            Op.CALL(
                gas=1_000_000,
                address=factory,
                args_size=Op.CALLDATASIZE,
                ret_offset=0,
                ret_size=32,
            ),
        )
        + Op.SSTORE(storage.store_next(created, "created"), Op.MLOAD(0))
    )
    tx = Transaction(
        sender=pre.fund_eoa(),
        to=caller,
        data=bytes(initcode),
    )
    state_test(
        pre=pre,
        tx=tx,
        post={
            caller: Account(storage=storage),
            account: Account(code=after),
            earlier: Account(code=new_indicator),
        },
        expected_block_access_list=BlockAccessListExpectation(
            account_expectations={
                account: BalAccountExpectation(code_changes=code_changes)
            }
        ),
    )


NEAR_MISSES = [
    "ef0100_22_bytes",
    "ef0100_24_bytes",
    "ef0101_22_bytes",
    "ef0101_24_bytes",
    "ef0102_23_bytes",
]
"""Codes that resemble a delegation indicator but are not one."""


def near_miss(shape: str, delegate: Address) -> Bytes:
    """Return the code of `shape` that all but designates `delegate`."""
    enabled = DelegationDesignation.ECDSA_ENABLED.designate(delegate)
    disabled = DelegationDesignation.ECDSA_DISABLED.designate(delegate)
    if shape == "ef0100_22_bytes":
        code = Bytes(enabled[:-1])
    elif shape == "ef0100_24_bytes":
        code = Bytes(enabled + b"\0")
    elif shape == "ef0101_22_bytes":
        code = Bytes(disabled[:-1])
    elif shape == "ef0101_24_bytes":
        code = Bytes(disabled + b"\0")
    elif shape == "ef0102_23_bytes":
        code = Bytes(b"\xef\x01\x02" + delegate)
    else:
        raise ValueError(shape)
    # One byte off in length, or in the last byte of the prefix.
    assert code not in (enabled, disabled)
    assert code[:2] == enabled[:2]
    assert abs(len(code) - len(enabled)) <= 1
    return code


@pytest.fixture
def sender(pre: Alloc, shape: str) -> EOA:
    """
    The account whose code is the near miss `shape`, or an EIP-7702
    delegation indicator. It signs the default typed transactions.
    """
    delegate = pre.deploy_contract(code=Op.STOP)
    if shape == "ef0100_23_bytes":
        code = DelegationDesignation.ECDSA_ENABLED.designate(delegate)
    else:
        code = near_miss(shape, delegate)
    return pre.fund_eoa(code=code)


@pytest.mark.pre_alloc_mutable()
@pytest.mark.parametrize(
    "shape",
    [
        *(
            pytest.param(shape, marks=pytest.mark.exception_test)
            for shape in NEAR_MISSES
        ),
        "ef0100_23_bytes",
    ],
)
@pytest.mark.with_all_typed_transactions(
    selector=lambda tx_type: tx_type != TransactionType.FRAME
)
def test_a_sender_with_a_near_miss_indicator_is_invalid(
    state_test: StateTestFiller,
    pre: Alloc,
    sender: EOA,
    typed_transaction: Transaction,
    shape: str,
) -> None:
    """
    Reject a transaction of any ECDSA-signed type whose sender's code
    resembles a delegation indicator, as code that is not one. The same
    transaction is valid for a sender with an EIP-7702 delegation
    indicator.
    """
    if shape == "ef0100_23_bytes":
        error = None
    else:
        error = TransactionException.SENDER_NOT_EOA
    before = pre[sender]
    assert before is not None
    tx = typed_transaction.copy(
        to=pre.deploy_contract(code=Op.STOP), error=error
    )
    state_test(pre=pre, tx=tx, post={sender: Account(code=before.code)})


@pytest.mark.pre_alloc_mutable()
@pytest.mark.parametrize("shape", [*NEAR_MISSES, "ef0100_23_bytes"])
def test_an_authority_with_a_near_miss_indicator_is_skipped(
    state_test: StateTestFiller, pre: Alloc, shape: str
) -> None:
    """
    Skip an EIP-7702 authorization whose authority's code resembles a
    delegation indicator, as code that is not one, and apply it for an
    authority with an EIP-7702 delegation indicator.
    """
    target = pre.deploy_contract(code=Op.STOP)
    other = pre.deploy_contract(code=Op.STOP)
    if shape == "ef0100_23_bytes":
        code = DelegationDesignation.ECDSA_ENABLED.designate(target)
    else:
        code = near_miss(shape, target)
    authority = pre.fund_eoa(code=code)
    tx = Transaction(
        sender=pre.fund_eoa(),
        to=other,
        authorization_list=[
            AuthorizationTuple(
                address=other, nonce=authority.nonce, signer=authority
            )
        ],
    )
    if shape == "ef0100_23_bytes":
        after = Account(
            code=DelegationDesignation.ECDSA_ENABLED.designate(other),
            nonce=int(authority.nonce) + 1,
        )
    else:
        after = Account(code=code, nonce=authority.nonce)
    state_test(pre=pre, tx=tx, post={authority: after})


@pytest.mark.pre_alloc_mutable()
@pytest.mark.parametrize("shape", [*NEAR_MISSES, "ef0100_23_bytes"])
@pytest.mark.parametrize("sent_in", ["transaction", "frame"])
def test_a_transaction_runs_a_near_miss_indicator_as_code(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    shape: str,
    sent_in: str,
) -> None:
    """
    Halt in a transaction, or in a `SENDER` frame, sent to an account
    whose code resembles a delegation indicator: it is no delegation to
    follow, so it runs as code, whose first byte is invalid, which burns
    the gas and leaves the account none of the value. The same
    transaction runs the delegate of an account with an EIP-7702
    delegation indicator.
    """
    # Enough for the delegate's store, as the control shows, so that
    # following the code would succeed.
    given = 1_000_000
    delegate_code = Op.SSTORE(1, 1)
    delegate = pre.deploy_contract(code=delegate_code)
    if shape == "ef0100_23_bytes":
        halts = False
        code = DelegationDesignation.ECDSA_ENABLED.designate(delegate)
        after = Account(balance_change=1, storage={1: 1})
    else:
        halts = True
        code = near_miss(shape, delegate)
        after = Account(balance_change=0, storage={})
    account = pre.fund_eoa(code=code)
    sender = pre.fund_eoa()
    access_list = None
    if halts:
        # No address the code's bytes could spell is read, whichever
        # way a short one is padded or a long one is cut.
        spelled = code[3:23]
        access_list = BlockAccessListExpectation(
            account_expectations={
                account: BalAccountExpectation.empty(),
                delegate: None,
                Address(spelled.ljust(20, b"\0")): None,
                Address(spelled.rjust(20, b"\0")): None,
                Address(code[-20:]): None,
            }
        )
    if sent_in == "transaction":
        tx = Transaction(sender=sender, to=account, value=1, gas_limit=given)
        if halts:
            tx = tx.copy(expected_receipt=TransactionReceipt(gas_used=given))
    elif sent_in == "frame":
        if halts:
            frame = Frame.sender(
                target=account,
                value=1,
                gas_limit=given,
                outcome=FrameOutcome.HALT,
            )
        else:
            frame = Frame.sender(
                target=account,
                value=1,
                gas_limit=given,
                outcome=FrameOutcome.SUCCESS,
                code=delegate_code,
                delegated=True,
            )
        tx = Transaction(
            sender=sender,
            frames=[Frame.proof(sender), Frame.verify(), frame],
        ).resolve_frames(fork)
    else:
        raise ValueError(sent_in)
    state_test(
        pre=pre,
        tx=tx,
        post={account: after},
        expected_block_access_list=access_list,
    )


def test_a_frame_that_approves_also_writes(
    state_test: StateTestFiller, pre: Alloc
) -> None:
    """
    Approve the transaction from a `DEFAULT` frame of the account after
    its call back into the account recorded the indicator: the frame keeps
    running the code it loaded, and its address is still the frame's
    target. The next frame runs as the approved sender and reads the
    indicator from the account.
    """
    approving = pre.deploy_contract(
        code=reentrant_wallet(
            Op.APPROVE(
                0, 0, FrameFlag.APPROVE_EXECUTION | FrameFlag.APPROVE_PAYMENT
            )
        )
    )
    second = pre.deploy_contract(code=Op.STOP)
    account = pre.fund_eoa(delegation=approving)
    written = DelegationDesignation.ECDSA_DISABLED.designate(second)
    recorder = pre.deploy_contract(
        code=Op.SSTORE(0, Op.CALLER)
        + Op.EXTCODECOPY(Op.CALLER, 0, 0, len(written))
        + Op.SSTORE(1, Op.MLOAD(0))
    )
    budget = {"gas_limit": 300_000, "state_gas_limit": 500_000}
    tx = Transaction(
        sender=account,
        frames=[
            Frame.default(
                target=account,
                flags=FrameFlag.APPROVE_EXECUTION | FrameFlag.APPROVE_PAYMENT,
                data=Hash(second, left_padding=True),
                **budget,
            ),
            Frame.sender(target=recorder, **budget),
        ],
    )
    state_test(
        pre=pre,
        tx=tx,
        post={
            account: Account(code=written, storage={1: 1}),
            recorder: Account(
                storage={0: account, 1: written.ljust(32, b"\0")}
            ),
        },
    )


@pytest.mark.pre_alloc_mutable()
@pytest.mark.parametrize("shape", NEAR_MISSES)
@pytest.mark.with_all_call_opcodes
def test_a_call_runs_a_near_miss_indicator_as_code(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    call_opcode: Op,
    shape: str,
) -> None:
    """
    Halt in a call to an account whose code resembles a delegation
    indicator: it is no delegation to follow, so it runs as code, whose
    first byte is invalid. The call costs one account access and all
    the gas it was given, with no charge for a delegate.
    """
    given = 100_000
    # Code any call opcode can run, a static call too.
    followed = pre.deploy_contract(code=Op.MSTORE(0, 1) + Op.RETURN(0, 32))
    account = pre.fund_eoa(code=near_miss(shape, followed))
    # Not all the gas: a halt burns what the call was given.
    measured = call_opcode(gas=given, address=account, address_warm=False)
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
        + Op.SSTORE(
            storage.store_next(0, "nothing returned"), Op.RETURNDATASIZE
        )
        + Op.SSTORE(storage.store_next(1, "reached"), 1)
    )
    tx = Transaction(sender=pre.fund_eoa(), to=caller)
    state_test(
        pre=pre,
        tx=tx,
        post={caller: Account(storage=storage)},
    )
