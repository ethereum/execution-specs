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
    DelegationDesignation,
    Fork,
    Frame,
    FrameFlag,
    FrameOutcome,
    FrameReceipt,
    FrameStatus,
    Hash,
    Header,
    Op,
    RecipientType,
    StateTestFiller,
    Storage,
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

WALLET = Op.SETSELFDELEGATE(Op.CALLDATALOAD(0)) + Op.SSTORE(1, 1)
"""Delegate code that sets slot 1 once the instruction has run."""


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
    old_indicator = DelegationDesignation.ECDSA_ENABLED.designate(wallet)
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
            account: Account(
                code=DelegationDesignation.ECDSA_DISABLED.designate(
                    new_delegate
                ),
                storage={1: 1},
            ),
        },
    )


def test_pushes_nothing(state_test: StateTestFiller, pre: Alloc) -> None:
    """
    Leave no result on the stack: the value under the argument is still
    the one `SSTORE` stores after the instruction.
    """
    wallet = pre.deploy_contract(
        code=Op.PUSH1(5)
        + Op.SETSELFDELEGATE(Op.CALLDATALOAD(0))
        + Op.PUSH1(1)
        + Op.SSTORE
    )
    new_delegate = pre.deploy_contract(code=Op.STOP)
    account = pre.fund_eoa(delegation=wallet)
    state_test(
        pre=pre,
        tx=disable_ecdsa(pre.fund_eoa(), account, new_delegate),
        post={
            account: Account(
                code=DelegationDesignation.ECDSA_DISABLED.designate(
                    new_delegate
                ),
                storage={1: 5},
            ),
        },
    )


def call_that_halts(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    call: Op,
    target: Address,
    target_code: Bytecode | bytes,
    target_delegated: bool,
    argument: Address | None = None,
) -> None:
    """
    Fill a test in which `call` to `target` runs the instruction and halts,
    which costs the call all the gas it was given and leaves `target_code`
    in the account. The argument is a contract, a valid delegate, unless
    the test gives one.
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
    if argument is None:
        argument = pre.deploy_contract(code=Op.STOP)
    tx = Transaction(
        sender=pre.fund_eoa(),
        to=caller,
        data=Hash(argument, left_padding=True),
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
    call_that_halts(state_test, pre, fork, call_opcode, probe, PROBE, False)


@pytest.mark.with_all_call_opcodes(
    selector=lambda call_opcode: call_opcode in (Op.DELEGATECALL, Op.CALLCODE)
)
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
        state_test, pre, fork, call_opcode, account, indicator, True
    )


def test_halts_in_a_static_call(
    state_test: StateTestFiller, pre: Alloc, fork: Fork
) -> None:
    """Halt in a static call of a delegated account."""
    probe = pre.deploy_contract(code=PROBE)
    account = pre.fund_eoa(delegation=probe)
    indicator = DelegationDesignation.ECDSA_ENABLED.designate(probe)
    call_that_halts(
        state_test, pre, fork, Op.STATICCALL, account, indicator, True
    )


def test_halts_on_an_empty_stack(
    state_test: StateTestFiller, pre: Alloc, fork: Fork
) -> None:
    """Halt in a delegated account when the stack holds no argument."""
    wallet = pre.deploy_contract(code=Op.SETSELFDELEGATE + Op.STOP)
    account = pre.fund_eoa(delegation=wallet)
    indicator = DelegationDesignation.ECDSA_ENABLED.designate(wallet)
    call_that_halts(state_test, pre, fork, Op.CALL, account, indicator, True)


@pytest.mark.parametrize("ending", ["stop", "revert", "halt"])
@pytest.mark.parametrize(
    "frame", ["sub_call", "sub_call_whose_caller_reverts", "transaction"]
)
def test_failed_frame_drops_the_pending_delegation(
    state_test: StateTestFiller, pre: Alloc, frame: str, ending: str
) -> None:
    """
    Keep the old delegation when the frame that ran the instruction
    reverts or halts, a sub-call the transaction survives or the
    transaction's own frame. The same frame ending with `STOP` writes
    it, unless its caller then reverts.
    """
    code = Op.SETSELFDELEGATE(Op.CALLDATALOAD(0))
    if frame == "sub_call_whose_caller_reverts":
        # A store the caller's revert undoes with the indicator.
        code += Op.SSTORE(1, 1)
    wallet = pre.deploy_contract(code=code + ENDINGS[ending])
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
    elif frame == "sub_call_whose_caller_reverts":
        reverting_caller = pre.deploy_contract(
            code=Op.MSTORE(0, Op.CALLDATALOAD(0))
            # Not all the gas: a halt burns what the call was given.
            + Op.MSTORE(0, Op.CALL(gas=100_000, address=account, args_size=32))
            + Op.REVERT(0, 32)
        )
        storage = Storage()
        caller = pre.deploy_contract(
            code=Op.MSTORE(0, Op.CALLDATALOAD(0))
            + Op.SSTORE(
                storage.store_next(0, "caller reverts"),
                Op.CALL(
                    address=reverting_caller,
                    args_size=32,
                    ret_offset=0,
                    ret_size=32,
                ),
            )
            + Op.SSTORE(
                storage.store_next(
                    int(ending == "stop"), "call to the account succeeds"
                ),
                Op.MLOAD(0),
            )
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
    )
    if ending == "stop" and frame != "sub_call_whose_caller_reverts":
        post[account] = Account(
            code=DelegationDesignation.ECDSA_DISABLED.designate(new_delegate)
        )
    else:
        post[account] = Account(
            code=DelegationDesignation.ECDSA_ENABLED.designate(wallet),
            storage={},
        )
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
        code=Op.SETSELFDELEGATE(Op.CALLDATALOAD(0)) + ENDINGS[ending]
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
        code = DelegationDesignation.ECDSA_DISABLED.designate(new_delegate)
    else:
        code = DelegationDesignation.ECDSA_ENABLED.designate(wallet)
    state_test(
        pre=pre,
        tx=tx,
        post={
            account: Account(code=code),
            observer: Account(storage={0: Bytes(code).keccak256()}),
        },
    )


def test_a_frame_writes_every_pending_delegation(
    state_test: StateTestFiller, pre: Alloc
) -> None:
    """
    Write the indicator of each account that ran the instruction in a
    frame of a frame transaction when that frame ends, the frame's target
    and an account that the target called alike, so the next frame sees
    both.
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
        verify = Op.SETSELFDELEGATE(new_delegate) + approve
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
            account: Account(
                code=DelegationDesignation.ECDSA_ENABLED.designate(wallet)
            ),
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
            if_false=Op.SETSELFDELEGATE(Op.CALLDATALOAD(0))
            + Op.SSTORE(1, 1)
            + Op.SSTORE(3, Op.CALL(gas=Op.GAS, address=Op.ADDRESS)),
        )
    )
    account = pre.fund_eoa(delegation=wallet)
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
                    new_delegate
                ),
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
        if_true=Op.SETSELFDELEGATE(Op.CALLDATALOAD(0)) + Op.SSTORE(1, 1),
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
    runs there, and halts that code for the zero address.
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
        designation = DelegationDesignation.ECDSA_ENABLED
    elif ecdsa == "disabled":
        txs.append(disable_ecdsa(relayer, account, wallet))
        designation = DelegationDesignation.ECDSA_DISABLED
    else:
        raise ValueError(ecdsa)
    txs.append(
        Transaction(
            sender=relayer,
            to=account,
            data=Hash(target, left_padding=True)
            + Hash(argument, left_padding=True),
        )
    )
    # The wallet sets slot 1 where its own code ran the instruction.
    slot_1 = 0
    if ecdsa == "disabled" or reached in ("the_delegate", "the_account"):
        slot_1 = 1
    if redelegates:
        code = DelegationDesignation.ECDSA_DISABLED.designate(new_delegate)
    else:
        code = designation.designate(wallet)
    # Slot 2 holds the result of the call that ran the instruction.
    after = Account(code=code, storage={1: slot_1, 2: int(redelegates), 3: 1})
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
        code=DelegationDesignation.ECDSA_DISABLED.designate(new_delegate),
        storage={2: 1, 3: 1},
    )
    state_test(pre=pre, tx=tx, post={account: after})


@pytest.mark.parametrize("call", [Op.DELEGATECALL, Op.CALLCODE])
def test_redelegates_the_account_that_runs_another_delegated_account(
    state_test: StateTestFiller, pre: Alloc, call: Op
) -> None:
    """
    Redelegate the account whose context the code runs in when a delegated
    account runs the code of another delegated account through
    `DELEGATECALL` or `CALLCODE`, and leave the account whose delegation
    the call followed as it was.
    """
    wallet = pre.deploy_contract(code=batching_wallet(call))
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


def test_the_same_delegate_again_does_not_halt(
    blockchain_test: BlockchainTestFiller, pre: Alloc
) -> None:
    """
    Record the indicator again for the delegate the account already
    names: pending from earlier in the transaction, and held in its
    code in the next. Each transaction adds one to slot 1.
    """
    wallet = pre.deploy_contract(
        code=Op.SETSELFDELEGATE(Op.CALLDATALOAD(0))
        + Op.SETSELFDELEGATE(Op.CALLDATALOAD(0))
        + Op.SSTORE(1, Op.ADD(Op.SLOAD(1), 1))
    )
    account = pre.fund_eoa(delegation=wallet)
    relayer = pre.fund_eoa()
    txs = [disable_ecdsa(relayer, account, wallet) for _ in range(2)]
    blockchain_test(
        pre=pre,
        blocks=[Block(txs=txs)],
        post={
            account: Account(
                code=DelegationDesignation.ECDSA_DISABLED.designate(wallet),
                storage={1: 2},
            ),
        },
    )


@pytest.mark.parametrize("second", ["another_delegate", "zero_address"])
def test_the_last_pending_delegation_is_written(
    state_test: StateTestFiller, pre: Alloc, second: str
) -> None:
    """
    Replace a pending indicator when the instruction runs again in the
    same transaction, and drop it when the second run halts on the zero
    address.
    """
    wallet = pre.deploy_contract(
        code=Op.SETSELFDELEGATE(Op.CALLDATALOAD(0))
        + Op.SSTORE(1, 1)
        + Op.SETSELFDELEGATE(Op.CALLDATALOAD(32))
        + Op.SSTORE(2, 1)
    )
    first = pre.deploy_contract(code=Op.STOP)
    account = pre.fund_eoa(delegation=wallet)
    if second == "another_delegate":
        other = pre.deploy_contract(code=Op.INVALID)
        data = Hash(first, left_padding=True) + Hash(other, left_padding=True)
        after = Account(
            code=DelegationDesignation.ECDSA_DISABLED.designate(other),
            storage={1: 1, 2: 1},
        )
    elif second == "zero_address":
        data = Hash(first, left_padding=True) + Hash(0)
        after = Account(
            code=DelegationDesignation.ECDSA_ENABLED.designate(wallet),
            storage={},
        )
    else:
        raise ValueError(second)
    tx = Transaction(sender=pre.fund_eoa(), to=account, data=data)
    state_test(pre=pre, tx=tx, post={account: after})


@pytest.mark.parametrize("ecdsa", ["enabled", "disabled"])
@pytest.mark.parametrize(
    "delegate",
    [
        "a_contract",
        "zero_address",
        "zero_address_under_high_bits",
        "no_account",
        "key_only_account",
        "delegated_account",
        "disabled_account",
        "the_account_itself",
        "a_precompile",
        "a_protocol_verifier",
    ],
)
def test_halts_for_a_delegate_with_no_code_to_run(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
    fork: Fork,
    delegate: str,
    ecdsa: str,
) -> None:
    """
    Halt for a delegate that would leave the account with no code to
    run, a delegated account and the account itself included, and keep
    the account's indicator, also when its ECDSA key is already
    disabled. A contract is the control.
    """
    wallet = pre.deploy_contract(code=WALLET)
    account = pre.fund_eoa(delegation=wallet)
    relayer = pre.fund_eoa()
    txs = []
    post: dict[Address, Account | None] = {}
    if ecdsa == "enabled":
        designation = DelegationDesignation.ECDSA_ENABLED
    elif ecdsa == "disabled":
        txs.append(disable_ecdsa(relayer, account, wallet))
        designation = DelegationDesignation.ECDSA_DISABLED
    else:
        raise ValueError(ecdsa)
    high_bits = b""
    if delegate == "a_contract":
        argument = pre.deploy_contract(code=Op.STOP)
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
        argument = pre.fund_eoa(delegation=wallet)
    elif delegate == "disabled_account":
        argument = pre.fund_eoa(delegation=wallet)
        txs.append(disable_ecdsa(relayer, argument, wallet))
        post[argument] = Account(
            code=DelegationDesignation.ECDSA_DISABLED.designate(wallet)
        )
    elif delegate == "the_account_itself":
        argument = account
    elif delegate == "a_precompile":
        argument = Address(fork.precompiles()[0])
    elif delegate == "a_protocol_verifier":
        argument = Address(fork.protocol_verifiers()[0])
    else:
        raise ValueError(delegate)
    halts = delegate != "a_contract"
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
    txs.append(Transaction(sender=relayer, to=caller, data=data))
    if halts:
        # A transaction to the account halts the same way and burns
        # its gas.
        given = 100_000
        txs.append(
            Transaction(
                sender=relayer,
                to=account,
                data=data,
                gas_limit=given,
                expected_receipt=TransactionReceipt(gas_used=given),
            )
        )
        code = designation.designate(wallet)
    else:
        code = DelegationDesignation.ECDSA_DISABLED.designate(argument)
    post[caller] = Account(storage=storage)
    # The wallet sets slot 1 after an instruction that did not halt.
    ran = ecdsa == "disabled" or not halts
    post[account] = Account(code=code, storage={1: int(ran)})
    blockchain_test(pre=pre, blocks=[Block(txs=txs)], post=post)


@pytest.mark.with_all_precompiles
def test_halts_for_a_precompile_delegate(
    state_test: StateTestFiller, pre: Alloc, fork: Fork, precompile: int
) -> None:
    """Halt for a delegate that is a precompile, which holds no code."""
    wallet = pre.deploy_contract(code=WALLET)
    account = pre.fund_eoa(delegation=wallet)
    call_that_halts(
        state_test,
        pre,
        fork,
        Op.CALL,
        account,
        DelegationDesignation.ECDSA_ENABLED.designate(wallet),
        True,
        argument=Address(precompile),
    )


@pytest.mark.with_all_protocol_verifiers
def test_halts_for_a_protocol_verifier_delegate(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    protocol_verifier: Address,
) -> None:
    """Halt for a delegate that is a protocol verifier."""
    wallet = pre.deploy_contract(code=WALLET)
    account = pre.fund_eoa(delegation=wallet)
    call_that_halts(
        state_test,
        pre,
        fork,
        Op.CALL,
        account,
        DelegationDesignation.ECDSA_ENABLED.designate(wallet),
        True,
        argument=protocol_verifier,
    )


@pytest.mark.with_all_create_opcodes
def test_halts_for_a_delegate_created_in_the_transaction(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
    fork: Fork,
    create_opcode: Op,
) -> None:
    """
    Halt for a delegate created earlier in the same transaction, whose
    code EIP-6780 still lets `SELFDESTRUCT` delete, and accept the same
    delegate in the next transaction.
    """
    wallet = pre.deploy_contract(code=WALLET)
    account = pre.fund_eoa(delegation=wallet)
    relayer = pre.fund_eoa()
    initcode = Op.RETURN(0, 1)
    # Not all the gas: a halt burns what the call was given.
    given = 100_000
    measured = Op.CALL(
        gas=given,
        address=account,
        args_size=32,
        address_warm=False,
        delegated_address=True,
        delegated_address_warm=False,
    )
    storage = Storage()
    factory = pre.deploy_contract(
        code=Op.MSTORE(0, Op.CALLDATALOAD(0))
        + Op.MSTORE(0, create_opcode(value=0, offset=0, size=len(initcode)))
        + CodeGasMeasure(
            code=measured,
            extra_stack_items=1,
            sstore_key=storage.store_next(
                measured.gas_cost(fork) + given, "gas the call costs"
            ),
        )
        + Op.SSTORE(
            storage.store_next(0, "call fails"),
            Op.CALL(gas=given, address=account, args_size=32),
        )
        + Op.SSTORE(storage.store_next(1, "reached"), 1)
    )
    created = compute_create_address(
        address=factory, nonce=1, initcode=initcode, opcode=create_opcode
    )
    txs = [
        Transaction(
            sender=relayer,
            to=factory,
            data=bytes(initcode).ljust(32, b"\0"),
        ),
        disable_ecdsa(relayer, account, created),
    ]
    blockchain_test(
        pre=pre,
        blocks=[Block(txs=txs)],
        post={
            factory: Account(storage=storage),
            created: Account(code=Op.STOP),
            account: Account(
                code=DelegationDesignation.ECDSA_DISABLED.designate(created),
                storage={1: 1},
            ),
        },
    )


@pytest.mark.parametrize(
    "shape",
    [
        "cold_delegate",
        "warm_delegate",
        "current_delegate",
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
    Charge the instruction's fixed cost and the account access of the
    delegate, as regular gas only, on every execution of it: the
    measurement and the receipt hold with and without a state gas
    reservoir, and the block's gas used is the state gas of the storage
    writes alone. Slot 2 shows the shape was reached where the final
    code does not.
    """
    # The transaction loaded the current delegate's code, so it is warm.
    delegate_warm = shape in ("warm_delegate", "current_delegate")
    measured: Bytecode = CodeGasMeasure(
        code=Op.SETSELFDELEGATE(
            Op.CALLDATALOAD(0), address_warm=delegate_warm
        ),
        overhead_cost=Op.CALLDATALOAD(0).gas_cost(fork),
        sstore_key=1,
    )
    earlier = pre.deploy_contract(code=Op.INVALID)
    reached = 0
    if shape == "warm_delegate":
        measured = Op.POP(Op.BALANCE(Op.CALLDATALOAD(0))) + measured
    elif shape == "second_in_the_transaction":
        measured = Op.SETSELFDELEGATE(earlier) + Op.SSTORE(2, 1) + measured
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
    argument = new_delegate
    if shape == "current_delegate":
        argument = wallet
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
    instruction = Op.SETSELFDELEGATE(address_warm=delegate_warm)
    blockchain_test(
        pre=pre,
        blocks=[Block(txs=txs, header_verify=Header(gas_used=state_gas))],
        post={
            account: Account(
                code=DelegationDesignation.ECDSA_DISABLED.designate(argument),
                storage={
                    1: instruction.gas_cost(fork),
                    2: reached,
                },
            ),
        },
    )


def test_gas_cost_in_a_frame(
    state_test: StateTestFiller, pre: Alloc, fork: Fork
) -> None:
    """
    Charge the instruction's fixed cost and the cold access of the
    delegate as execution gas inside a frame of a frame transaction,
    which carries a state gas budget of its own.
    """
    measured = CodeGasMeasure(
        code=Op.SETSELFDELEGATE(Op.CALLDATALOAD(0)),
        overhead_cost=Op.CALLDATALOAD(0).gas_cost(fork),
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
                code=DelegationDesignation.ECDSA_DISABLED.designate(
                    new_delegate
                ),
                storage={1: Op.SETSELFDELEGATE.gas_cost(fork)},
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
        code = DelegationDesignation.ECDSA_ENABLED.designate(delegate)
    elif indicator == "ecdsa_disabled":
        wallet = pre.deploy_contract(code=WALLET)
        account = pre.fund_eoa(delegation=wallet)
        txs.append(disable_ecdsa(relayer, account, delegate))
        code = DelegationDesignation.ECDSA_DISABLED.designate(delegate)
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
        code = DelegationDesignation.ECDSA_ENABLED.designate(delegate)
    elif indicator == "ecdsa_disabled":
        wallet = pre.deploy_contract(code=WALLET)
        account = pre.fund_eoa(delegation=wallet)
        txs.append(disable_ecdsa(relayer, account, delegate))
        code = DelegationDesignation.ECDSA_DISABLED.designate(delegate)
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
        creation = Op.SETSELFDELEGATE(delegate) + Op.STOP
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


def test_the_running_code_stays_loaded(
    state_test: StateTestFiller, pre: Alloc
) -> None:
    """
    Keep `CODESIZE` and `CODECOPY` on the code the frame loaded, and
    `EXTCODEHASH`, `EXTCODECOPY` and `EXTCODESIZE` of its own address on
    the old indicator, after the instruction runs in that frame.
    """
    code = (
        Op.SETSELFDELEGATE(Op.CALLDATALOAD(0))
        + Op.SSTORE(1, 1)
        + Op.SSTORE(2, Op.CODESIZE)
        + Op.CODECOPY(0, 0, 32)
        + Op.SSTORE(3, Op.MLOAD(0))
        + Op.SSTORE(4, Op.EXTCODEHASH(Op.ADDRESS))
        + Op.EXTCODECOPY(Op.ADDRESS, 0, 0, 32)
        + Op.SSTORE(5, Op.MLOAD(0))
        + Op.SSTORE(6, Op.EXTCODESIZE(Op.ADDRESS))
    )
    wallet = pre.deploy_contract(code=code)
    new_delegate = pre.deploy_contract(code=Op.STOP)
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
                    new_delegate
                ),
                storage={
                    1: 1,
                    2: len(code),
                    3: Hash(bytes(code)[:32]),
                    4: Bytes(old_indicator).keccak256(),
                    5: Hash(old_indicator, right_padding=True),
                    6: len(old_indicator),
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
def test_warms_the_delegate_unless_it_halts(
    state_test: StateTestFiller, pre: Alloc, fork: Fork, delegate: str
) -> None:
    """
    Add the delegate to the accessed addresses: reading its balance
    after the instruction costs a warm access. A halt on a delegate
    without code undoes that with the rest of its frame.
    """
    wallet = pre.deploy_contract(code=PROBE)
    account = pre.fund_eoa(delegation=wallet)
    if delegate == "a_contract":
        argument = pre.deploy_contract(code=Op.STOP)
        code = DelegationDesignation.ECDSA_DISABLED.designate(argument)
    elif delegate == "key_only_account":
        argument = pre.fund_eoa()
        code = DelegationDesignation.ECDSA_ENABLED.designate(wallet)
    else:
        raise ValueError(delegate)
    halts = delegate == "key_only_account"
    read = Op.BALANCE.with_metadata(address_warm=not halts)
    storage = Storage()
    caller = pre.deploy_contract(
        code=Op.MSTORE(0, Op.CALLDATALOAD(0))
        + Op.SSTORE(
            storage.store_next(not halts, "call result"),
            # Not all the gas: a halt burns what the call was given.
            Op.CALL(gas=100_000, address=account, args_size=32),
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
            account: Account(code=code),
        },
    )


def test_the_delegate_stays_warm_in_the_next_frame(
    state_test: StateTestFiller, pre: Alloc, fork: Fork
) -> None:
    """
    Keep the delegate in the accessed addresses after the frame that ran
    the instruction: reading its balance in the next frame costs a warm
    access.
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
    warm = Op.BALANCE.with_metadata(address_warm=True).gas_cost(fork)
    state_test(
        pre=pre,
        tx=tx,
        post={
            account: Account(
                code=DelegationDesignation.ECDSA_DISABLED.designate(
                    new_delegate
                )
            ),
            meter: Account(storage={1: warm}),
        },
    )


@pytest.mark.parametrize(
    "shape",
    [
        "first_disable",
        "new_delegate",
        "same_delegate",
        "away_and_back",
        "halted",
        "reverted",
        "two_frames",
        "failed_batch",
    ],
)
def test_block_access_list_holds_the_write(
    blockchain_test: BlockchainTestFiller, pre: Alloc, fork: Fork, shape: str
) -> None:
    """
    Record the write in the block access list as one code change of the
    account, at the index of its transaction, and none for an instruction
    that leaves the code as it was or for two frames that redelegate
    away and back. The first disable changes the code
    even for the delegate the account already has. The old delegate
    and the instruction's argument are read, also by an instruction
    that halts or whose frame reverts. A failed atomic batch undoes the
    write of its own frame and keeps the one of the frame before it.
    """
    code = Op.SETSELFDELEGATE(Op.CALLDATALOAD(0)) + Conditional(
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
    read = [wallet]
    blocks = [Block(txs=[earlier])]
    if shape == "first_disable":
        tx = earlier
        blocks = []
    elif shape == "new_delegate":
        tx = disable_ecdsa(relayer, account, new_delegate)
        written = new_delegate
        read.append(new_delegate)
    elif shape == "same_delegate":
        tx = disable_ecdsa(relayer, account, wallet)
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
    elif shape == "halted":
        tx = disable_ecdsa(relayer, account, Address(0))
        read.append(Address(0))
    elif shape == "reverted":
        read.append(new_delegate)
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
        read += [next_wallet, new_delegate]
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
        read += [next_wallet, new_delegate]
    else:
        raise ValueError(shape)

    not_read = {next_wallet, new_delegate} - set(read)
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
                    account: BalAccountExpectation(code_changes=code_changes),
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
            )
        },
    )


@pytest.mark.parametrize(
    "shape", ["no_delegation", "out_of_gas", "precompile", "protocol_verifier"]
)
def test_block_access_list_holds_the_argument_once_it_is_read(
    blockchain_test: BlockchainTestFiller, pre: Alloc, fork: Fork, shape: str
) -> None:
    """
    Record the instruction's argument in the block access list only
    when the instruction reads its code: not when it halts for an
    account without a delegation or runs out of gas on its own cost,
    and also when the argument is a precompile or a protocol verifier.
    """
    probe = pre.deploy_contract(code=PROBE)
    target: Address = pre.fund_eoa(delegation=probe)
    argument = pre.deploy_contract(code=Op.STOP)
    # Not all the gas: a halt burns what the call was given.
    given = 100_000
    read = False
    if shape == "no_delegation":
        target = probe
    elif shape == "out_of_gas":
        given = PROBE.gas_cost(fork) - 1
    elif shape == "precompile":
        argument = fork.precompiles()[0]
        read = True
    elif shape == "protocol_verifier":
        argument = fork.protocol_verifiers()[0]
        read = True
    else:
        raise ValueError(shape)
    storage = Storage()
    caller = pre.deploy_contract(
        code=Op.MSTORE(0, Op.CALLDATALOAD(0))
        + Op.SSTORE(
            storage.store_next(0, "call fails"),
            Op.CALL(gas=given, address=target, args_size=32),
        )
        + Op.SSTORE(storage.store_next(1, "reached"), 1)
    )
    tx = Transaction(
        sender=pre.fund_eoa(),
        to=caller,
        data=Hash(argument, left_padding=True),
    )
    expectations: dict[Address, BalAccountExpectation | None] = {
        argument: None
    }
    if read:
        expectations[argument] = BalAccountExpectation.empty()
    blockchain_test(
        pre=pre,
        blocks=[
            Block(
                txs=[tx],
                expected_block_access_list=BlockAccessListExpectation(
                    account_expectations=expectations
                ),
            )
        ],
        post={caller: Account(storage=storage)},
    )


def test_halts_for_a_delegate_created_in_an_earlier_frame(
    state_test: StateTestFiller, pre: Alloc
) -> None:
    """
    Halt for a delegate that an earlier frame of the same frame
    transaction created: the transaction, not the frame, is what
    EIP-6780 counts.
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
                code=DelegationDesignation.ECDSA_ENABLED.designate(wallet),
                storage={},
            ),
        },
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
    post = {
        account: Account(
            code=DelegationDesignation.ECDSA_DISABLED.designate(new_delegate)
        )
    }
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
        # The first account's run warms the delegate for the second.
        fixed_warm = (
            Op.SETSELFDELEGATE(new_delegate, address_warm=True) + Op.STOP
        )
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
            + fixed.gas_cost(fork)
            + fixed_warm.gas_cost(fork)
        )
        to = pre.deploy_contract(code=both)
        post = {
            account: Account(
                code=DelegationDesignation.ECDSA_DISABLED.designate(
                    new_delegate
                )
            ),
            other: Account(
                code=DelegationDesignation.ECDSA_DISABLED.designate(
                    new_delegate
                )
            ),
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
            expected_receipt=TransactionReceipt(gas_used=gas_used),
        )
    txs.append(tx)
    blockchain_test(pre=pre, blocks=[Block(txs=txs)], post=post)


@pytest.mark.parametrize("gas", ["its_cost", "one_less"])
@pytest.mark.parametrize("delegate_warm", [False, True])
def test_runs_out_of_gas_below_its_cost(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    gas: str,
    delegate_warm: bool,
) -> None:
    """
    Run in a call given exactly the gas the instruction and its argument
    cost, for a cold delegate and for a warm one, and halt out of gas in
    a call given one less.
    """
    probe = (
        Op.SETSELFDELEGATE(Op.CALLDATALOAD(0), address_warm=delegate_warm)
        + Op.STOP
    )
    wallet = pre.deploy_contract(code=probe)
    new_delegate = pre.deploy_contract(code=Op.STOP)
    account = pre.fund_eoa(delegation=wallet)
    warm_up = Bytecode()
    if delegate_warm:
        warm_up = Op.POP(Op.BALANCE(Op.CALLDATALOAD(0)))
    if gas == "its_cost":
        given = probe.gas_cost(fork)
        succeeds = 1
        code = DelegationDesignation.ECDSA_DISABLED.designate(new_delegate)
    elif gas == "one_less":
        given = probe.gas_cost(fork) - 1
        succeeds = 0
        code = DelegationDesignation.ECDSA_ENABLED.designate(wallet)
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
    valid when the frame that ran the instruction reverted.
    """
    wallet = pre.deploy_contract(
        code=Op.SETSELFDELEGATE(Op.CALLDATALOAD(0)) + ENDINGS[ending]
    )
    account = pre.fund_eoa(delegation=wallet)
    recorder = pre.deploy_contract(code=Op.SSTORE(0, Op.CALLER))
    signed = Transaction(sender=account, to=recorder)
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
            account: Account(
                code=DelegationDesignation.ECDSA_ENABLED.designate(wallet)
            ),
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
        code=Op.SETSELFDELEGATE(Op.CALLDATALOAD(0)) + Op.SELFDESTRUCT(heir)
    )
    new_delegate = pre.deploy_contract(code=Op.STOP)
    account = pre.fund_eoa(amount=7, delegation=wallet)
    state_test(
        pre=pre,
        tx=disable_ecdsa(pre.fund_eoa(), account, new_delegate),
        post={
            account: Account(
                code=DelegationDesignation.ECDSA_DISABLED.designate(
                    new_delegate
                ),
                balance=0,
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
    disabled = Account(
        code=DelegationDesignation.ECDSA_DISABLED.designate(new_delegate),
        storage={1: 1},
    )
    state_test(
        pre=pre,
        tx=disable_ecdsa(pre.fund_eoa(), caller, new_delegate),
        post=dict.fromkeys(accounts, disabled),
    )


@pytest.mark.parametrize("ending", ["stop", "revert", "halt", "bad_delegate"])
def test_failed_inner_frame_keeps_the_outer_pending_delegation(
    state_test: StateTestFiller, pre: Alloc, ending: str
) -> None:
    """
    Restore the indicator that was pending when a frame was entered, not
    the account's code, when that frame runs the instruction again and
    reverts or halts, also when the instruction itself halts on a
    delegate without code.
    """
    inner = pre.deploy_contract(code=Op.INVALID)
    if ending == "bad_delegate":
        inner = pre.fund_eoa()
        inner_ending: Bytecode = Op.STOP
    else:
        inner_ending = ENDINGS[ending]
    wallet = pre.deploy_contract(
        code=Conditional(
            condition=Op.EQ(Op.CALLDATASIZE, 32),
            if_true=Op.SETSELFDELEGATE(Op.CALLDATALOAD(0)) + inner_ending,
            if_false=Op.SETSELFDELEGATE(Op.CALLDATALOAD(0))
            + Op.SSTORE(1, 1)
            + Op.MSTORE(0, Op.CALLDATALOAD(32))
            # Not all the gas: a halt burns what the call was given.
            + Op.SSTORE(
                2, Op.CALL(gas=100_000, address=Op.ADDRESS, args_size=32)
            )
            + Op.SSTORE(3, 1),
        )
    )
    outer = pre.deploy_contract(code=Op.STOP)
    account = pre.fund_eoa(delegation=wallet)
    tx = Transaction(
        sender=pre.fund_eoa(),
        to=account,
        data=Hash(outer, left_padding=True) + Hash(inner, left_padding=True),
    )
    if ending == "stop":
        written = inner
    elif ending in ("revert", "halt", "bad_delegate"):
        written = outer
    else:
        raise ValueError(ending)
    state_test(
        pre=pre,
        tx=tx,
        post={
            account: Account(
                code=DelegationDesignation.ECDSA_DISABLED.designate(written),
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
        expected_receipt=expected_receipt,
    )
    created = tx.created_contract
    post: dict[Address, Account | None]
    if deposit == "succeeds":
        post = {
            account: Account(
                code=DelegationDesignation.ECDSA_DISABLED.designate(
                    new_delegate
                )
            ),
            created: Account(code=Op.STOP),
        }
    elif deposit == "fails":
        post = {
            account: Account(
                code=DelegationDesignation.ECDSA_ENABLED.designate(wallet),
                storage={},
            ),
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
def test_a_failed_deposit_of_an_inner_creation_drops_the_pending_delegation(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    create_opcode: Op,
    deposit: str,
) -> None:
    """
    Drop the indicator that an account recorded in a call from initcode
    when the creation then fails to deposit its code: the failed creation
    restores the pending indicators its frame was entered with, so the
    one an account recorded before the creation is written, and the
    transaction that made it succeeds. A creation that deposits its
    code keeps both.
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
    initcode = (
        Op.MSTORE(0, new_delegate)
        + Op.POP(Op.CALL(gas=100_000, address=account, args_size=32))
        + Op.MSTORE8(0, first_byte)
        + Op.RETURN(0, size)
    )
    factory = pre.deploy_contract(
        code=Op.CALLDATACOPY(0, 0, Op.CALLDATASIZE)
        + Op.MSTORE(0, create_opcode(value=0, offset=0, size=Op.CALLDATASIZE))
        + Op.RETURN(0, 32)
    )
    created = Address(0)
    after = DelegationDesignation.ECDSA_ENABLED.designate(wallet)
    if deposit in ("succeeds", "largest"):
        created = compute_create_address(
            address=factory, nonce=1, initcode=initcode, opcode=create_opcode
        )
        after = DelegationDesignation.ECDSA_DISABLED.designate(new_delegate)
    storage = Storage()
    caller = pre.deploy_contract(
        code=Op.MSTORE(0, new_delegate)
        + Op.SSTORE(
            storage.store_next(1, "earlier account records"),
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
            earlier: Account(
                code=DelegationDesignation.ECDSA_DISABLED.designate(
                    new_delegate
                )
            ),
        },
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
        # way a short one is padded.
        spelled = code[3:23]
        access_list = BlockAccessListExpectation(
            account_expectations={
                account: BalAccountExpectation.empty(),
                delegate: None,
                Address(spelled.ljust(20, b"\0")): None,
                Address(spelled.rjust(20, b"\0")): None,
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
    Write the indicator recorded by a `DEFAULT` frame that then approves
    the transaction, since `APPROVE` ends the frame successfully. The next
    frame runs as the approved sender and reads the indicator from the
    account.
    """
    approving = pre.deploy_contract(
        code=Op.SETSELFDELEGATE(Op.CALLDATALOAD(0))
        + Op.APPROVE(
            0, 0, FrameFlag.APPROVE_EXECUTION | FrameFlag.APPROVE_PAYMENT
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
            account: Account(code=written),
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
