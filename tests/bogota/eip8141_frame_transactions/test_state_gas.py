"""
State gas tests for
[EIP-8141: Frame Transaction](https://eips.ethereum.org/EIPS/eip-8141).

Each frame meters gas as a transaction does under EIP-8037: its state gas
limit is a reservoir that state charges draw from first, and they spill
into its execution gas once the reservoir is empty. An `SSTORE` returning
a slot to its transaction-start value refills the frame that clears it,
also when an earlier frame paid for the slot. The pools belong to one
frame, and a frame that fails or is unrolled ends without having used
state gas.
"""

from typing import Any, Dict, List, Tuple

import pytest
from execution_testing import (
    EOA,
    Account,
    Address,
    Alloc,
    Bytecode,
    Bytes,
    Fork,
    Frame,
    FrameOutcome,
    GasConsumer,
    Header,
    Op,
    StateTestFiller,
    Transaction,
    TransactionException,
)

from .spec import Spec, ref_spec_8141

REFERENCE_SPEC_GIT_PATH = ref_spec_8141.git_path
REFERENCE_SPEC_VERSION = ref_spec_8141.version

pytestmark = pytest.mark.valid_from("Bogota")

UNTOUCHED = (0, 0)
"""A write that leaves an empty slot empty."""

CREATE = (0, 1)
"""A write that creates a slot, charging its state gas."""

MODIFY = (1, 2)
"""A write that changes a slot created earlier in the transaction."""

SPENT_SENDER_BALANCE = 10**15
"""Balance a sender transfers away before its payment is approved."""


def clear(current: int = 1) -> Tuple[int, int]:
    """
    Return a write that clears a slot created earlier in the transaction,
    refilling its state gas.
    """
    return (current, 0)


def slot_state_gas(fork: Fork) -> int:
    """Return the state gas one slot creation charges."""
    return Op.SSTORE(0, 1).state_cost(fork)


def sentry_slack(fork: Fork) -> int:
    """
    Return the execution gas a frame needs on top of its cost to pass the
    EIP-2200 check of a cheap last `SSTORE`. It is far below the state gas
    of a slot, so it never pays for one.
    """
    slack = fork.gas_costs().CALL_STIPEND + 1
    assert slack < slot_state_gas(fork)
    return slack


def slot_writer(
    first: Tuple[int, int] = UNTOUCHED,
    second: Tuple[int, int] = UNTOUCHED,
    *,
    warm: bool = False,
    then: Bytecode | None = None,
) -> Bytecode:
    """
    Return code that stores the two words of its call data in slots 0 and
    1. The bytes are the same for every write, given as the slot's current
    and new value: the writes only price the code.
    """
    code = Bytecode()
    for slot, (current, new) in enumerate((first, second)):
        code += Op.SSTORE(
            slot,
            Op.CALLDATALOAD(32 * slot),
            key_warm=warm,
            original_value=0,
            current_value=current,
            new_value=new,
        )
    return code + (Op.STOP if then is None else then)


def write_data(
    first: Tuple[int, int] = UNTOUCHED, second: Tuple[int, int] = UNTOUCHED
) -> Bytes:
    """Return the call data that makes a `slot_writer` do both writes."""
    return Bytes(
        b"".join(new.to_bytes(32, "big") for _, new in (first, second))
    )


def writer_frame(
    fork: Fork,
    writer: Address,
    first: Tuple[int, int] = UNTOUCHED,
    second: Tuple[int, int] = UNTOUCHED,
    *,
    warm: bool = True,
    **overrides: Any,
) -> Frame:
    """
    Return a frame making a `slot_writer` do both writes, budgeted no
    state gas and no execution gas that could pay for any.
    """
    fields: Dict[str, Any] = {
        "code": slot_writer(first, second, warm=warm),
        "gas_limit_delta": sentry_slack(fork),
        "state_gas_limit": 0,
        **overrides,
    }
    return Frame.default(
        target=writer, data=write_data(first, second), warm=warm, **fields
    )


@pytest.mark.parametrize(
    "shortfall",
    [
        pytest.param(0, id="covered"),
        pytest.param(1, id="one_short"),
    ],
)
@pytest.mark.parametrize(
    "spilled",
    [
        pytest.param("nothing", id="reservoir_pays"),
        pytest.param("one", id="execution_gas_pays_one"),
        pytest.param("all", id="execution_gas_pays_all"),
    ],
)
def test_state_gas_spill(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    spilled: str,
    shortfall: int,
) -> None:
    """
    Pay for a slot from the frame's state gas limit, and from its execution
    gas for the part the limit does not cover. The receipt counts the whole
    charge as state gas, above the state gas limit when it spills. One gas
    less than both need halts the frame.
    """
    sender = pre.fund_eoa()
    code = Op.SSTORE(0, 1) + Op.STOP
    target = pre.deploy_contract(code=code)
    spill = {"nothing": 0, "one": 1, "all": slot_state_gas(fork)}[spilled]

    tx = Transaction(
        sender=sender,
        frames=[
            Frame.verify(),
            Frame.default(
                target=target,
                code=code,
                gas_limit_delta=spill - shortfall,
                state_gas_limit_delta=-spill,
                outcome=(
                    FrameOutcome.HALT if shortfall else FrameOutcome.SUCCESS
                ),
            ),
        ],
    ).resolve_frames(fork)

    state_test(
        pre=pre,
        tx=tx,
        post={
            sender: Account(nonce=1),
            target: Account(storage={0: 0 if shortfall else 1}),
        },
        blockchain_test_header_verify=Header(
            gas_used=tx.frame_settlement(fork).block_header_gas_used()
        ),
    )


@pytest.mark.parametrize(
    "reservoir,child_gas_delta,created",
    [
        pytest.param(0, 0, True, id="reservoir_pays"),
        pytest.param(-1, 1, True, id="child_gas_pays_one"),
        pytest.param(-1, 0, False, id="one_short"),
    ],
)
def test_child_call_state_gas(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    reservoir: int,
    child_gas_delta: int,
    created: bool,
) -> None:
    """
    Pay for a slot that a child call creates from the frame's whole state
    gas limit, then from the execution gas of the child alone: one gas
    short halts the child, however much its caller still holds.
    """
    sender = pre.fund_eoa()
    child_code = Op.SSTORE(0, 1) + Op.STOP
    child = pre.deploy_contract(code=child_code)
    child_gas = child_code.execution_cost(fork) + child_gas_delta
    caller = pre.deploy_contract(
        code=Op.POP(Op.CALL(gas=child_gas, address=child)) + Op.STOP
    )

    tx = Transaction(
        sender=sender,
        frames=[
            Frame.verify(),
            Frame.default(
                target=caller,
                state_gas_limit=slot_state_gas(fork) + reservoir,
                pin_gas=False,
                state_gas_used=slot_state_gas(fork) if created else 0,
            ),
        ],
    ).resolve_frames(fork)

    state_test(
        pre=pre,
        tx=tx,
        post={
            sender: Account(nonce=1),
            child: Account(storage={0: 1 if created else 0}),
        },
    )


@pytest.mark.parametrize(
    "spills",
    [
        pytest.param(False, id="refills_reservoir"),
        pytest.param(True, id="refills_execution_gas"),
    ],
)
def test_same_frame_refill(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    spills: bool,
) -> None:
    """
    Create a slot, clear it and create another with state gas for only one:
    the refill returns to the pool that paid, the frame's reservoir or its
    execution gas, and pays for the second slot.
    """
    sender = pre.fund_eoa()
    code = (
        Op.SSTORE(0, 1)
        + Op.SSTORE(0, 0, key_warm=True, current_value=1, new_value=0)
        + Op.SSTORE(1, 1)
        + Op.STOP
    )
    target = pre.deploy_contract(code=code)
    one_slot = slot_state_gas(fork)

    tx = Transaction(
        sender=sender,
        frames=[
            Frame.verify(),
            Frame.default(
                target=target,
                code=code,
                gas_limit_delta=one_slot if spills else 0,
                state_gas_limit=0 if spills else one_slot,
            ),
        ],
    ).resolve_frames(fork)

    state_test(
        pre=pre,
        tx=tx,
        post={
            sender: Account(nonce=1),
            target: Account(storage={0: 0, 1: 1}),
        },
    )


@pytest.mark.parametrize(
    "spends_refill",
    [
        pytest.param(False, id="refill_unspent"),
        pytest.param(True, id="refill_spent"),
    ],
)
def test_cross_frame_refill(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    spends_refill: bool,
) -> None:
    """
    Clear a slot that an earlier frame created. The refill goes to the
    clearing frame, which can create another slot with it, and the receipt
    of the frame that paid does not change. Left unspent, the refill lowers
    what the payer is charged, although the clearing frame's receipt
    reports no state gas.
    """
    sender = pre.fund_eoa()
    writer = pre.deploy_contract(code=slot_writer())
    one_slot = slot_state_gas(fork)
    probe_code = (
        Op.SSTORE(0, Op.FRAMEPARAM(2, Spec.FRAMEPARAM_STATE_GAS_USED))
        # Plus one, so that the zero differs from a slot never written.
        + Op.SSTORE(
            1, Op.ADD(1, Op.FRAMEPARAM(3, Spec.FRAMEPARAM_STATE_GAS_USED))
        )
        + Op.STOP
    )
    probe = pre.deploy_contract(code=probe_code)

    tx = Transaction(
        sender=sender,
        frames=[
            Frame.verify(),
            writer_frame(
                fork, writer, CREATE, warm=False, state_gas_limit=one_slot
            ),
            writer_frame(
                fork, writer, clear(), CREATE if spends_refill else UNTOUCHED
            ),
            Frame.default(target=probe, code=probe_code),
        ],
    ).resolve_frames(fork)
    settlement = tx.frame_settlement(fork)
    # The premise: the payer is charged for the slots that remain.
    assert settlement.state_gas == (3 if spends_refill else 2) * one_slot

    state_test(
        pre=pre,
        tx=tx,
        post={
            sender: Account(nonce=1),
            writer: Account(storage={0: 0, 1: 1 if spends_refill else 0}),
            probe: Account(storage={0: one_slot, 1: 1}),
        },
        blockchain_test_header_verify=Header(
            gas_used=settlement.block_header_gas_used()
        ),
    )


def test_refill_stays_in_frame(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
) -> None:
    """
    Leave a refill unspent and create a slot in the next frame, which has no
    state gas of its own: it halts, since no gas passes between frames.
    """
    sender = pre.fund_eoa()
    writer = pre.deploy_contract(code=slot_writer())

    tx = Transaction(
        sender=sender,
        frames=[
            Frame.verify(),
            writer_frame(
                fork,
                writer,
                CREATE,
                warm=False,
                state_gas_limit=slot_state_gas(fork),
            ),
            writer_frame(fork, writer, clear()),
            writer_frame(
                fork, writer, UNTOUCHED, CREATE, outcome=FrameOutcome.HALT
            ),
        ],
    ).resolve_frames(fork)

    state_test(
        pre=pre,
        tx=tx,
        post={
            sender: Account(nonce=1),
            writer: Account(storage={0: 0, 1: 0}),
        },
    )


@pytest.mark.parametrize(
    "spilled",
    [
        pytest.param(True, id="after_spill"),
        pytest.param(False, id="without_spill"),
    ],
)
def test_cross_frame_refill_pays_for_execution(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    spilled: bool,
) -> None:
    """
    Spend a refill for an earlier frame's slot on execution. It returns to
    the clearing frame's execution gas only as far as the frame spilled
    itself. Without a spill it fills the reservoir, which cannot pay for
    execution, so a frame one gas short halts.
    """
    sender = pre.fund_eoa()
    one_slot = slot_state_gas(fork)
    burn = GasConsumer(gas=one_slot, fork=fork) + Op.STOP
    writer = pre.deploy_contract(code=slot_writer(then=burn))
    # Slot 0 is written first, so the spill comes before the refill.
    first = CREATE if spilled else UNTOUCHED

    tx = Transaction(
        sender=sender,
        frames=[
            Frame.verify(),
            writer_frame(
                fork,
                writer,
                UNTOUCHED,
                CREATE,
                warm=False,
                code=slot_writer(UNTOUCHED, CREATE, then=burn),
                state_gas_limit=one_slot,
            ),
            writer_frame(
                fork,
                writer,
                first,
                clear(),
                code=slot_writer(first, clear(), warm=True, then=burn),
                gas_limit_delta=sentry_slack(fork) if spilled else -1,
                outcome=(
                    FrameOutcome.SUCCESS if spilled else FrameOutcome.HALT
                ),
            ),
        ],
    ).resolve_frames(fork)

    state_test(
        pre=pre,
        tx=tx,
        post={
            sender: Account(nonce=1),
            writer: Account(storage={0: 1, 1: 0} if spilled else {0: 0, 1: 1}),
        },
    )


def test_refill_after_intermediate_modification(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
) -> None:
    """
    Create, modify and clear a slot in three frames. The modification
    charges no state gas, and the refill goes to the frame that clears the
    slot, although that frame never saw the value it was created with.
    """
    sender = pre.fund_eoa()
    writer = pre.deploy_contract(code=slot_writer())

    tx = Transaction(
        sender=sender,
        frames=[
            Frame.verify(),
            writer_frame(
                fork,
                writer,
                CREATE,
                warm=False,
                state_gas_limit=slot_state_gas(fork),
            ),
            writer_frame(fork, writer, MODIFY),
            writer_frame(fork, writer, clear(current=2), CREATE),
        ],
    ).resolve_frames(fork)

    state_test(
        pre=pre,
        tx=tx,
        post={
            sender: Account(nonce=1),
            writer: Account(storage={0: 0, 1: 1}),
        },
    )


@pytest.mark.parametrize(
    "rollback",
    [
        "reverted_call",
        "halted_call",
        "reverted_frame",
        "halted_frame",
        "unrolled_batch",
    ],
)
def test_rolled_back_refill(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    rollback: str,
) -> None:
    """
    Undo a refill together with the write that cleared the slot, when its
    call, its frame or its atomic batch is rolled back. A later frame that
    clears the slot for good gets the refill, and creates another slot with
    it.
    """
    sender = pre.fund_eoa()
    writer = pre.deploy_contract(code=slot_writer())
    one_slot = slot_state_gas(fork)

    def forwarding(target: Address, then: Bytecode) -> Bytecode:
        """Return code passing its call data to `target`, then `then`."""
        return (
            Op.CALLDATACOPY(0, 0, Op.CALLDATASIZE)
            + Op.POP(
                Op.CALL(
                    # Leave most of the frame's gas to the caller.
                    gas=50_000,
                    address=target,
                    args_size=Op.CALLDATASIZE,
                )
            )
            + then
        )

    halts = rollback.startswith("halted")
    failing = pre.deploy_contract(
        code=forwarding(writer, Op.INVALID if halts else Op.REVERT(0, 0))
    )
    failure = FrameOutcome.HALT if halts else FrameOutcome.REVERT

    rolled_back: List[Frame]
    if rollback in ("reverted_call", "halted_call"):
        # The caller then creates a slot, which only its own state gas can
        # pay for.
        caller = pre.deploy_contract(
            code=forwarding(failing, Op.SSTORE(0, 1) + Op.STOP)
        )
        rolled_back = [
            Frame.default(
                target=caller,
                data=write_data(clear()),
                state_gas_limit=one_slot,
                pin_gas=False,
                state_gas_used=one_slot,
            )
        ]
    elif rollback in ("reverted_frame", "halted_frame"):
        rolled_back = [
            Frame.default(
                target=failing,
                data=write_data(clear()),
                state_gas_limit=0,
                pin_gas=False,
                outcome=failure,
            )
        ]
    elif rollback == "unrolled_batch":
        reverter = pre.deploy_contract(code=Op.REVERT(0, 0))
        rolled_back = Frame.batch(
            writer_frame(fork, writer, clear()),
            Frame.default(
                target=reverter,
                code=Op.REVERT(0, 0),
                outcome=FrameOutcome.REVERT,
            ),
        )
    else:
        raise ValueError(f"unknown rollback: {rollback}")

    tx = Transaction(
        sender=sender,
        frames=[
            Frame.verify(),
            writer_frame(
                fork, writer, CREATE, warm=False, state_gas_limit=one_slot
            ),
            *rolled_back,
            writer_frame(fork, writer, clear(), CREATE),
        ],
    ).resolve_frames(fork)

    state_test(
        pre=pre,
        tx=tx,
        post={
            sender: Account(nonce=1),
            writer: Account(storage={0: 0, 1: 1}),
        },
    )


@pytest.mark.parametrize(
    "outcome",
    [
        pytest.param(FrameOutcome.REVERT, id="reverts"),
        pytest.param(FrameOutcome.HALT, id="halts"),
    ],
)
def test_failed_frame_uses_no_state_gas(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    outcome: FrameOutcome,
) -> None:
    """
    Fail a frame that paid for one slot from its reservoir and for another
    from its execution gas. Both charges are returned: a revert reports the
    execution gas without the spill, and a halt consumes the execution gas
    limit but leaves the state gas limit to the payer.
    """
    sender = pre.fund_eoa()
    failure = Op.REVERT(0, 0) if outcome is FrameOutcome.REVERT else Op.INVALID
    code = Op.SSTORE(0, 1) + Op.SSTORE(1, 1) + failure
    target = pre.deploy_contract(code=code)
    one_slot = slot_state_gas(fork)

    tx = Transaction(
        sender=sender,
        frames=[
            Frame.verify(),
            Frame.default(
                target=target,
                code=code,
                gas_limit_delta=one_slot,
                state_gas_limit=one_slot,
                outcome=outcome,
            ),
        ],
    ).resolve_frames(fork)

    state_test(
        pre=pre,
        tx=tx,
        post={
            sender: Account(nonce=1),
            target: Account(storage={0: 0, 1: 0}),
        },
    )


def test_unrolled_frame_uses_no_state_gas(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
) -> None:
    """
    Unroll a completed frame that paid for one slot from its reservoir and
    for another from its execution gas. Both charges are returned to the
    payer, and a later frame reads the frame's execution gas without the
    spill and no state gas.
    """
    sender = pre.fund_eoa()
    writer = pre.deploy_contract(code=slot_writer())
    reverter = pre.deploy_contract(code=Op.REVERT(0, 0))
    probe_code = (
        Op.SSTORE(0, Op.FRAMEPARAM(2, Spec.FRAMEPARAM_EXECUTION_GAS_USED))
        # Plus one, so that the zero differs from a slot never written.
        + Op.SSTORE(
            1, Op.ADD(1, Op.FRAMEPARAM(2, Spec.FRAMEPARAM_STATE_GAS_USED))
        )
        + Op.STOP
    )
    probe = pre.deploy_contract(code=probe_code)
    one_slot = slot_state_gas(fork)

    tx = Transaction(
        sender=sender,
        frames=[
            Frame.verify(),
            *Frame.batch(
                writer_frame(
                    fork,
                    writer,
                    CREATE,
                    CREATE,
                    warm=False,
                    gas_limit_delta=one_slot,
                    state_gas_limit=one_slot,
                ),
                Frame.default(
                    target=reverter,
                    code=Op.REVERT(0, 0),
                    outcome=FrameOutcome.REVERT,
                ),
            ),
            Frame.default(target=probe, code=probe_code),
        ],
    ).resolve_frames(fork)
    assert tx.frames is not None
    unrolled = tx.frames[2].receipt(fork)

    state_test(
        pre=pre,
        tx=tx,
        post={
            sender: Account(nonce=1),
            writer: Account(storage={0: 0, 1: 0}),
            probe: Account(storage={0: unrolled.gas_used, 1: 1}),
        },
    )


UNFUNDED_SENDERS = pytest.mark.parametrize(
    "sender_state",
    [
        pytest.param("absent", id="sender_absent"),
        pytest.param("emptied", id="sender_emptied_by_earlier_frame"),
    ],
)
"""
The two ways a sender has no account when its payment is approved:
none in the pre-state, or one an earlier frame spent down to empty —
present in the state but empty, so `APPROVE` still creates it.
"""


def unfunded_sender(
    pre: Alloc, sender_state: str
) -> Tuple[EOA, List[Frame], Address | None]:
    """
    Return the sender, the frames that run between its execution and
    payment approvals, and the account those frames pay, if any.
    """
    if sender_state == "absent":
        return pre.fund_eoa(amount=0), [], None
    elif sender_state == "emptied":
        sender = pre.fund_eoa(amount=SPENT_SENDER_BALANCE)
        recipient = pre.fund_eoa(amount=1)
        spend = Frame.sender(target=recipient, value=SPENT_SENDER_BALANCE)
        return sender, [spend], recipient
    else:
        raise ValueError(f"unknown sender state: {sender_state}")


@UNFUNDED_SENDERS
@pytest.mark.parametrize(
    "spills",
    [
        pytest.param(False, id="reservoir_pays"),
        pytest.param(True, id="execution_gas_pays"),
    ],
)
def test_approve_creates_sender(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    sender_state: str,
    spills: bool,
) -> None:
    """
    Approve payment for a sender whose account does not exist.

    Incrementing the nonce creates the sender account, and `APPROVE`
    charges the account creation to the approving frame — here inside the
    payer's protocol default code, whose only execution charge is the
    payer's cold access at frame entry. The frame's limits hold exactly
    both charges; the unaffordable test below is one gas short.
    """
    sender, spend_frames, recipient = unfunded_sender(pre, sender_state)
    payer = pre.fund_eoa()
    sender_creation = fork.gas_costs().NEW_ACCOUNT

    tx = Transaction(
        sender=sender,
        frames=[
            Frame.proof(sender),
            Frame.proof(payer),
            Frame.verify(flags=Spec.APPROVE_EXECUTION),
            *spend_frames,
            Frame.verify(
                flags=Spec.APPROVE_PAYMENT,
                target=payer,
                gas_limit_delta=sender_creation if spills else 0,
                state_gas_limit=0 if spills else sender_creation,
                state_gas_used=sender_creation,
            ),
        ],
    ).resolve_frames(fork, payer=payer)

    post: Dict[Address, Account] = {sender: Account(nonce=1, balance=0)}
    if recipient is not None:
        post[recipient] = Account(balance_change=SPENT_SENDER_BALANCE)
    state_test(pre=pre, tx=tx, post=post)


@UNFUNDED_SENDERS
@pytest.mark.exception_test
def test_approve_sender_creation_unaffordable(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    sender_state: str,
) -> None:
    """
    Reject a frame transaction whose payment approval cannot cover the
    sender's account creation.

    The approving `VERIFY` frame's limits are one gas short of its entry
    access and the account creation, so the `APPROVE` inside the payer's
    protocol default code halts the frame exceptionally, with no approval
    effects — and a failing `VERIFY` frame invalidates the transaction.
    """
    sender, spend_frames, recipient = unfunded_sender(pre, sender_state)
    payer = pre.fund_eoa()

    tx = Transaction(
        sender=sender,
        frames=[
            Frame.proof(sender),
            Frame.proof(payer),
            Frame.verify(flags=Spec.APPROVE_EXECUTION),
            *spend_frames,
            Frame.verify(
                flags=Spec.APPROVE_PAYMENT,
                target=payer,
                gas_limit_delta=0,
                state_gas_limit=fork.gas_costs().NEW_ACCOUNT - 1,
            ),
        ],
        error=TransactionException.TYPE_6_INVALID_FRAME_EXECUTION,
    ).resolve_frames(fork)

    post: Dict[Address, Account] = {}
    if recipient is not None:
        post = {
            sender: Account(nonce_change=0, balance_change=0),
            recipient: Account(balance_change=0),
        }
    state_test(pre=pre, tx=tx, post=post)
