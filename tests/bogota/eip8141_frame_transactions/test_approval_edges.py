"""
`APPROVE` edge-case tests for
[EIP-8141: Frame Transaction](https://eips.ethereum.org/EIPS/eip-8141).

Each test isolates one check of §`APPROVE` Behavior. A refused
`APPROVE` reverts only its own call frame, so most tests reach it
through a self-call and store the call's result plus one: 2 for
success, 1 for a refusal, 0 if the call never ran.
"""

from typing import Dict, List

import pytest
from execution_testing import (
    Account,
    Alloc,
    Bytes,
    CodeGasMeasure,
    Conditional,
    Environment,
    Fork,
    Frame,
    FrameMode,
    FrameOutcome,
    GasFee,
    Op,
    Opcode,
    StateTestFiller,
    Transaction,
    TransactionException,
    compute_create_address,
)
from execution_testing import Macros as Om

from .helpers import (
    APPROVE_ALL,
    BASE_FEE,
    PRIORITY_FEE,
    fee_budget,
)
from .proof_helpers import DIGEST
from .spec import Spec, ref_spec_8141

REFERENCE_SPEC_GIT_PATH = ref_spec_8141.git_path
REFERENCE_SPEC_VERSION = ref_spec_8141.version

pytestmark = pytest.mark.valid_from("Bogota")

FUNDS = 10**18
"""Balance of every approving account: far above any `max_cost` here."""

FRAME_GAS = 400_000
"""Execution gas budget of the frames whose code makes nested calls."""


@pytest.mark.parametrize(
    "reentry",
    [
        pytest.param(True, id="helper_calls_back_into_target"),
        pytest.param(False, id="helper_approves_itself"),
    ],
)
def test_approve_reached_through_another_contract(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    reentry: bool,
) -> None:
    """
    Test that `APPROVE` checks only `ADDRESS`, not the call chain.

    A helper that calls back into the sender lets the sender approve. A
    helper that runs `APPROVE` itself is refused, as every other check
    passes, and the sender then approves at the frame's top level.
    """
    helper_code = (
        Op.POP(
            Op.CALL(gas=Op.GAS, address=Op.CALLER, args_offset=0, args_size=1)
        )
        + Op.STOP
        if reentry
        else APPROVE_ALL
    )
    helper = pre.deploy_contract(code=helper_code, balance=FUNDS)
    record = Op.SSTORE(0, Op.ADD(1, Op.CALL(gas=Op.GAS, address=helper)))
    # The frame supplies no calldata; the helper's call back supplies
    # one byte.
    sender_code = Conditional(
        condition=Op.CALLDATASIZE,
        if_true=APPROVE_ALL,
        if_false=record + (Op.STOP if reentry else APPROVE_ALL),
    )
    sender = pre.deploy_contract(code=sender_code, balance=FUNDS)

    tx = Transaction(
        sender=sender,
        nonce=1,
        frames=[
            Frame.default(
                flags=Spec.APPROVE_EXECUTION_AND_PAYMENT,
                target=sender,
                gas_limit=FRAME_GAS,
                pin_gas=False,
                state_gas_used=record.state_cost(fork),
            ),
        ],
    ).resolve_frames(fork)

    state_test(
        pre=pre,
        tx=tx,
        post={
            sender: Account(
                nonce=2,
                # 2: the helper's call succeeded; 1: it was refused.
                storage={0: 2 if reentry else 1},
            ),
        },
    )


@pytest.mark.with_all_call_opcodes
@pytest.mark.with_all_frame_modes(
    # A proof frame runs its verifier in the pure context, where
    # `APPROVE` always halts.
    selector=lambda frame_mode: frame_mode != FrameMode.PROOF
)
def test_approve_in_subcall(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    call_opcode: Opcode,
    frame_mode: FrameMode,
) -> None:
    """
    Test that `APPROVE` in another contract's code, run in a subcall of
    the frame's resolved target, approves payment only while `ADDRESS`
    is still the resolved target, in a frame of each mode: through
    `DELEGATECALL` and `CALLCODE`, and not through `CALL` and
    `STATICCALL`.

    The payer's frame succeeds whether or not its subcall approves, so
    a refusal leaves payment to a second payer in the last frame, which
    could not approve if the payer had.
    """
    if call_opcode in (Op.DELEGATECALL, Op.CALLCODE):
        approves = True
    elif call_opcode in (Op.CALL, Op.STATICCALL):
        approves = False
    else:
        raise ValueError(f"unknown call_opcode: {call_opcode!r}")
    sender = pre.fund_eoa()
    callee = pre.deploy_contract(code=Op.APPROVE(0, 0, Spec.APPROVE_PAYMENT))
    payer = pre.deploy_contract(
        code=Op.POP(call_opcode(gas=Op.GAS, address=callee)) + Op.STOP,
        balance=FUNDS,
    )
    second_payer = pre.fund_eoa(amount=FUNDS)

    frames = [
        Frame.proof(sender),
        Frame.verify(flags=Spec.APPROVE_EXECUTION),
        Frame(
            mode=frame_mode,
            flags=Spec.APPROVE_PAYMENT,
            target=payer,
            gas_limit=FRAME_GAS,
            pin_gas=False,
        ),
    ]
    if not approves:
        frames.insert(1, Frame.proof(second_payer))
        frames.append(
            Frame.verify(flags=Spec.APPROVE_PAYMENT, target=second_payer)
        )
    paying, not_paying = (
        (payer, second_payer) if approves else (second_payer, payer)
    )
    # The receipt names the account that paid. The payer's frame does
    # not pin its gas, so the fee itself is not checked.
    tx = Transaction(sender=sender, frames=frames).resolve_frames(
        fork, payer=paying
    )

    state_test(
        pre=pre,
        tx=tx,
        post={
            sender: Account(nonce=1),
            not_paying: Account(balance=FUNDS),
        },
    )


@pytest.mark.parametrize(
    "execution_first",
    [
        pytest.param(True, id="execution_then_payment"),
        pytest.param(False, id="payment_then_execution"),
    ],
)
def test_split_approval_order(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    execution_first: bool,
) -> None:
    """
    Test that payment cannot be approved before execution.

    One frame approves each scope in its own self-call. Execution first,
    both succeed; payment first, the payment approval is refused and a
    later sponsor frame pays instead.
    """
    first, second = (
        (Spec.APPROVE_EXECUTION, Spec.APPROVE_PAYMENT)
        if execution_first
        else (Spec.APPROVE_PAYMENT, Spec.APPROVE_EXECUTION)
    )
    call_self = Op.CALL(
        gas=Op.GAS, address=Op.ADDRESS, args_offset=0, args_size=1
    )
    record = (
        Op.MSTORE8(0, first)
        + Op.SSTORE(0, Op.ADD(1, call_self))
        + Op.MSTORE8(0, second)
        + Op.SSTORE(1, Op.ADD(1, call_self))
    )
    sender_code = Conditional(
        condition=Op.CALLDATASIZE,
        if_true=Op.APPROVE(0, 0, Op.SHR(248, Op.CALLDATALOAD(0))),
        if_false=record + Op.STOP,
    )
    sender = pre.deploy_contract(code=sender_code, balance=FUNDS)
    payer = pre.fund_eoa(amount=FUNDS)

    frames: List[Frame] = [
        # Both cases carry the payer's proof, so only the approval order
        # differs; `execution_then_payment` has no sponsor frame and
        # never reads it.
        Frame.proof(payer),
        Frame.default(
            flags=Spec.APPROVE_EXECUTION_AND_PAYMENT,
            target=sender,
            gas_limit=FRAME_GAS,
            pin_gas=False,
            state_gas_used=record.state_cost(fork),
        ),
    ]
    if not execution_first:
        frames.append(Frame.verify(flags=Spec.APPROVE_PAYMENT, target=payer))

    tx = Transaction(
        sender=sender,
        nonce=1,
        frames=frames,
    ).resolve_frames(fork, payer=sender if execution_first else payer)

    state_test(
        pre=pre,
        tx=tx,
        post={
            sender: Account(
                nonce=2,
                storage={0: 2 if execution_first else 1, 1: 2},
            ),
        },
    )


@pytest.mark.parametrize(
    "sponsor_pays_first",
    [
        pytest.param(False, id="sender_paid_first"),
        pytest.param(True, id="sponsor_paid_first"),
    ],
)
def test_second_payment_approval_refused(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    sponsor_pays_first: bool,
) -> None:
    """
    Test that a sponsor's payment approval is refused once the sender,
    or an earlier sponsor, is the payer, although the sponsor can afford
    `max_cost`.
    """
    sender = pre.fund_eoa()
    record = Op.SSTORE(0, Op.ADD(1, Op.CALL(gas=Op.GAS, address=Op.ADDRESS)))
    # The frame supplies calldata, the self-call none.
    sponsor_code = Conditional(
        condition=Op.CALLDATASIZE,
        if_true=record + Op.STOP,
        if_false=Op.APPROVE(0, 0, Spec.APPROVE_PAYMENT),
    )
    sponsor = pre.deploy_contract(code=sponsor_code, balance=FUNDS)
    sponsor_frame = Frame.default(
        flags=Spec.APPROVE_PAYMENT,
        target=sponsor,
        data=Bytes(b"\x01"),
        gas_limit=FRAME_GAS,
        pin_gas=False,
        state_gas_used=record.state_cost(fork),
    )

    if sponsor_pays_first:
        # A codeless sponsor approves through default code, which reads
        # its own proof frame.
        first_payer = pre.fund_eoa(amount=FUNDS)
        frames = [
            Frame.proof(sender),
            Frame.proof(first_payer),
            Frame.verify(flags=Spec.APPROVE_EXECUTION),
            Frame.verify(flags=Spec.APPROVE_PAYMENT, target=first_payer),
            sponsor_frame,
        ]
    else:
        first_payer = sender
        frames = [Frame.verify(), sponsor_frame]

    tx = Transaction(
        sender=sender,
        frames=frames,
    ).resolve_frames(fork, payer=first_payer)

    state_test(
        pre=pre,
        tx=tx,
        post={
            sender: Account(nonce=1),
            sponsor: Account(nonce=1, balance=FUNDS, storage={0: 1}),
        },
    )


@pytest.mark.parametrize(
    "scope",
    [
        pytest.param(Spec.APPROVE_EXECUTION, id="execution_again"),
        pytest.param(
            Spec.APPROVE_EXECUTION_AND_PAYMENT,
            id="execution_and_payment_after_execution",
        ),
    ],
)
def test_execution_approval_refused_once_granted(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    scope: int,
) -> None:
    """
    Test that execution cannot be approved again, alone or with
    payment, once a `VERIFY` frame approved it; a sponsor then pays.
    """
    call_self = Op.CALL(
        gas=Op.GAS, address=Op.ADDRESS, args_offset=0, args_size=1
    )
    record = Op.SSTORE(0, Op.ADD(1, call_self))
    # The `VERIFY` frame supplies no calldata, the `DEFAULT` frame two
    # bytes, and its self-call one.
    sender_code = Conditional(
        condition=Op.CALLDATASIZE,
        if_true=Conditional(
            condition=Op.EQ(Op.CALLDATASIZE, 2),
            if_true=record + Op.STOP,
            if_false=Op.APPROVE(0, 0, scope),
        ),
        if_false=Op.APPROVE(0, 0, Spec.APPROVE_EXECUTION),
    )
    sender = pre.deploy_contract(code=sender_code, balance=FUNDS)
    payer = pre.fund_eoa(amount=FUNDS)

    tx = Transaction(
        sender=sender,
        nonce=1,
        frames=[
            Frame.proof(payer),
            Frame.verify(flags=Spec.APPROVE_EXECUTION, pin_gas=False),
            Frame.default(
                flags=scope,
                target=sender,
                data=Bytes(b"\x01\x01"),
                gas_limit=FRAME_GAS,
                pin_gas=False,
                state_gas_used=record.state_cost(fork),
            ),
            Frame.verify(flags=Spec.APPROVE_PAYMENT, target=payer),
        ],
    ).resolve_frames(fork, payer=payer)

    state_test(
        pre=pre,
        tx=tx,
        post={
            sender: Account(nonce=2, balance=FUNDS, storage={0: 1}),
        },
    )


@pytest.mark.parametrize(
    "allowed,scope",
    [
        pytest.param(
            Spec.APPROVE_NONE,
            Spec.APPROVE_EXECUTION,
            id="execution_in_unflagged_frame",
        ),
        pytest.param(
            Spec.APPROVE_NONE,
            Spec.APPROVE_PAYMENT,
            id="payment_in_unflagged_frame",
        ),
        pytest.param(
            Spec.APPROVE_PAYMENT,
            Spec.APPROVE_EXECUTION,
            id="execution_in_payment_frame",
        ),
        pytest.param(
            Spec.APPROVE_EXECUTION,
            Spec.APPROVE_PAYMENT,
            id="payment_in_execution_frame",
        ),
        pytest.param(
            Spec.APPROVE_EXECUTION,
            Spec.APPROVE_EXECUTION_AND_PAYMENT,
            id="both_in_execution_frame",
        ),
        pytest.param(
            Spec.APPROVE_PAYMENT,
            Spec.APPROVE_EXECUTION_AND_PAYMENT,
            id="both_in_payment_frame",
        ),
    ],
)
def test_scope_beyond_frame_flags_refused(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    allowed: int,
    scope: int,
) -> None:
    """
    Test that a self-call asking for a scope outside the frame's flags
    is refused, with every other check passing, and later frames
    approve instead.
    """
    if scope == Spec.APPROVE_PAYMENT:
        # Approved by the first frame, so the ordering check passes.
        execution_first = True
        top_level_scope = Spec.APPROVE_EXECUTION
    elif scope in (
        Spec.APPROVE_EXECUTION,
        Spec.APPROVE_EXECUTION_AND_PAYMENT,
    ):
        execution_first = False
        top_level_scope = Spec.APPROVE_EXECUTION_AND_PAYMENT
    else:
        raise ValueError(f"unknown scope: {scope!r}")
    assert scope & ~allowed, "the scope must exceed the frame's flags"
    call_self = Op.CALL(
        gas=Op.GAS, address=Op.ADDRESS, args_offset=0, args_size=1
    )
    record = Op.SSTORE(0, Op.ADD(1, call_self))
    # The `VERIFY` frames supply no calldata, the `DEFAULT` frame two
    # bytes, and its self-call one.
    sender_code = Conditional(
        condition=Op.CALLDATASIZE,
        if_true=Conditional(
            condition=Op.EQ(Op.CALLDATASIZE, 2),
            if_true=record + Op.STOP,
            if_false=Op.APPROVE(0, 0, scope),
        ),
        if_false=Op.APPROVE(0, 0, top_level_scope),
    )
    sender = pre.deploy_contract(code=sender_code, balance=FUNDS)
    payer = pre.fund_eoa(amount=FUNDS)

    probe = Frame.default(
        flags=allowed,
        target=sender,
        data=Bytes(b"\x01\x01"),
        gas_limit=FRAME_GAS,
        pin_gas=False,
        state_gas_used=record.state_cost(fork),
    )
    frames: List[Frame]
    if execution_first:
        frames = [
            Frame.proof(payer),
            Frame.verify(flags=Spec.APPROVE_EXECUTION, pin_gas=False),
            probe,
            Frame.verify(flags=Spec.APPROVE_PAYMENT, target=payer),
        ]
    else:
        frames = [Frame.proof(payer), probe, Frame.verify(pin_gas=False)]

    tx = Transaction(
        sender=sender,
        nonce=1,
        frames=frames,
    ).resolve_frames(fork, payer=payer if execution_first else sender)

    state_test(
        pre=pre,
        tx=tx,
        post={
            sender: Account(nonce=2, storage={0: 1}),
        },
    )


@pytest.mark.parametrize(
    "scopes,refused",
    [
        pytest.param(
            [Spec.APPROVE_EXECUTION, Spec.APPROVE_PAYMENT],
            False,
            id="execution_then_payment",
        ),
        # §APPROVE Behavior, `APPROVE_PAYMENT`: "If `sender_approved ==
        # false`, revert the current call frame."
        pytest.param(
            [Spec.APPROVE_PAYMENT, Spec.APPROVE_EXECUTION],
            True,
            id="payment_before_execution",
            marks=pytest.mark.exception_test,
        ),
        # §APPROVE Behavior, `APPROVE_PAYMENT`: "If `payer` was already
        # set, revert the current call frame." The second payer can
        # afford `max_cost`, so only the first approval refuses it.
        pytest.param(
            [Spec.APPROVE_EXECUTION_AND_PAYMENT, Spec.APPROVE_PAYMENT],
            True,
            id="second_payment_approval",
            marks=pytest.mark.exception_test,
        ),
        # §APPROVE Behavior, `APPROVE_EXECUTION`: "If `sender_approved ==
        # true`, revert the current call frame."
        pytest.param(
            [
                Spec.APPROVE_EXECUTION,
                Spec.APPROVE_EXECUTION,
                Spec.APPROVE_PAYMENT,
            ],
            True,
            id="second_execution_approval",
            marks=pytest.mark.exception_test,
        ),
        # §APPROVE Behavior, `APPROVE_EXECUTION_AND_PAYMENT`: "If
        # `sender_approved` or `payer` was already set, revert the
        # current call frame."
        pytest.param(
            [Spec.APPROVE_EXECUTION, Spec.APPROVE_EXECUTION_AND_PAYMENT],
            True,
            id="execution_and_payment_after_execution",
            marks=pytest.mark.exception_test,
        ),
    ],
)
def test_default_code_approval_refusals(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    scopes: List[int],
    refused: bool,
) -> None:
    """
    Test that default code `APPROVE` is subject to the ordering checks:
    a refused one reverts its `VERIFY` frame and invalidates the
    transaction. Payment-only frames target the payer, the others the
    sender.
    """
    sender = pre.fund_eoa()
    payer = pre.fund_eoa(amount=FUNDS)
    frames = [Frame.proof(sender)]
    if Spec.APPROVE_PAYMENT in scopes:
        frames.append(Frame.proof(payer))
    frames += [
        Frame.verify(flags=scope, target=payer)
        if scope == Spec.APPROVE_PAYMENT
        else Frame.verify(flags=scope)
        for scope in scopes
    ]
    tx = Transaction(
        sender=sender,
        frames=frames,
        error=(
            TransactionException.TYPE_6_INVALID_FRAME_EXECUTION
            if refused
            else None
        ),
    ).resolve_frames(fork, payer=payer)

    post = {
        sender: Account(nonce=0 if refused else 1),
        payer: Account(
            nonce=0,
            balance_change=(
                0
                if refused
                else -GasFee(
                    tx, gas=tx.frame_settlement(fork).payer_gas_used()
                )
            ),
        ),
    }
    state_test(pre=pre, tx=tx, post=post)


@pytest.mark.exception_test
@pytest.mark.parametrize(
    "scope",
    [
        pytest.param(Spec.APPROVE_EXECUTION, id="execution"),
        pytest.param(Spec.APPROVE_PAYMENT, id="payment"),
        pytest.param(
            Spec.APPROVE_EXECUTION_AND_PAYMENT, id="execution_and_payment"
        ),
    ],
)
def test_default_code_refuses_explicit_digest_proof(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    scope: int,
) -> None:
    """
    Test that default code refuses a proof frame proving its target's
    signature over an explicit digest rather than the canonical signature
    hash. The proof is a valid secp256k1 signature from the frame's
    target, so only its `msg` sets it apart from an authorizing one.
    """
    sender = pre.fund_eoa(amount=FUNDS)
    payer = pre.fund_eoa(amount=FUNDS)

    sponsored = [
        Frame.verify(flags=Spec.APPROVE_EXECUTION),
        Frame.verify(flags=Spec.APPROVE_PAYMENT, target=payer),
    ]
    if scope == Spec.APPROVE_EXECUTION:
        frames = [
            Frame.proof(sender, msg=DIGEST),
            Frame.proof(payer),
            *sponsored,
        ]
    elif scope == Spec.APPROVE_PAYMENT:
        frames = [
            Frame.proof(sender),
            Frame.proof(payer, msg=DIGEST),
            *sponsored,
        ]
    elif scope == Spec.APPROVE_EXECUTION_AND_PAYMENT:
        frames = [
            Frame.proof(sender, msg=DIGEST),
            Frame.verify(flags=Spec.APPROVE_EXECUTION_AND_PAYMENT),
        ]
    else:
        raise ValueError(f"unknown scope: {scope}")

    tx = Transaction(
        sender=sender,
        frames=frames,
        error=TransactionException.TYPE_6_INVALID_FRAME_EXECUTION,
    ).resolve_frames(fork, payer=sender if len(frames) == 2 else payer)

    state_test(
        pre=pre,
        tx=tx,
        post={
            sender: Account(nonce=0, balance=FUNDS),
            payer: Account(nonce=0, balance=FUNDS),
        },
    )


@pytest.mark.parametrize(
    "payment_target,proven,valid",
    [
        pytest.param(
            "sender", ["sender"], True, id="sender_pays_on_one_proof"
        ),
        pytest.param(
            "payer", ["sender", "payer"], True, id="payer_pays_on_own_proof"
        ),
        pytest.param(
            "payer",
            ["sender"],
            False,
            id="payer_without_proof",
            marks=pytest.mark.exception_test,
        ),
        pytest.param(
            "payer",
            ["payer"],
            False,
            id="sender_without_proof",
            marks=pytest.mark.exception_test,
        ),
    ],
)
def test_default_code_claim_of_frame_target(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    payment_target: str,
    proven: List[str],
    valid: bool,
) -> None:
    """
    Test that the default code of each `VERIFY` frame tests for the
    secp256k1 claim of that frame's resolved target: a sponsor's frame
    needs the sponsor's proof and the sender's frame the sender's,
    while one proof serves both frames of a sender that pays for itself.
    """
    accounts = {
        "sender": pre.fund_eoa(amount=FUNDS),
        "payer": pre.fund_eoa(amount=FUNDS),
    }
    sender, payer = accounts["sender"], accounts[payment_target]
    tx = Transaction(
        sender=sender,
        frames=[
            *[Frame.proof(accounts[account]) for account in proven],
            Frame.verify(flags=Spec.APPROVE_EXECUTION),
            Frame.verify(flags=Spec.APPROVE_PAYMENT, target=payer),
        ],
        error=(
            None
            if valid
            else TransactionException.TYPE_6_INVALID_FRAME_EXECUTION
        ),
    ).resolve_frames(fork, payer=payer)

    # Only the payer's balance changes, by the fee of a valid transaction.
    fee = (
        GasFee(tx, gas=tx.frame_settlement(fork).payer_gas_used())
        if valid
        else 0
    )
    post = {
        account: Account(
            nonce=int(valid and account == sender),
            balance_change=-fee if account == payer else 0,
        )
        for account in accounts.values()
    }
    state_test(pre=pre, tx=tx, post=post)


@pytest.mark.parametrize(
    "granted",
    [
        pytest.param(True, id="granted_returns_memory"),
        pytest.param(False, id="scope_zero_refused"),
    ],
)
def test_approve_return_data(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    granted: bool,
) -> None:
    """
    Test that a granted `APPROVE` returns its memory region to the
    caller as return data, and that scope 0 is refused. A refused
    call's return data is not read: the EIP leaves it unspecified.
    """
    inner = Op.MSTORE(0, 0xBEEF) + Op.APPROVE(
        0,
        32,
        Spec.APPROVE_EXECUTION_AND_PAYMENT if granted else Spec.APPROVE_NONE,
    )
    call_self = Op.CALL(
        gas=Op.GAS, address=Op.ADDRESS, args_offset=0, args_size=1
    )
    record = Op.SSTORE(0, Op.ADD(1, call_self))
    if granted:
        # Slot 1 records the return data size, slot 2 the returned word.
        record += (
            Op.SSTORE(1, Op.RETURNDATASIZE)
            + Op.RETURNDATACOPY(0, 0, 32)
            + Op.SSTORE(2, Op.MLOAD(0))
        )
    outer = record + (Op.STOP if granted else APPROVE_ALL)
    sender_code = Conditional(
        condition=Op.CALLDATASIZE, if_true=inner, if_false=outer
    )
    sender = pre.deploy_contract(code=sender_code, balance=FUNDS)

    tx = Transaction(
        sender=sender,
        nonce=1,
        frames=[
            Frame.default(
                flags=Spec.APPROVE_EXECUTION_AND_PAYMENT,
                target=sender,
                gas_limit=FRAME_GAS,
                pin_gas=False,
                state_gas_used=record.state_cost(fork),
            ),
        ],
    ).resolve_frames(fork)

    storage: Dict[int, int] = {0: 2, 1: 32, 2: 0xBEEF} if granted else {0: 1}
    state_test(
        pre=pre,
        tx=tx,
        post={sender: Account(nonce=2, storage=storage)},
    )


def test_code_after_approve_does_not_run(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
) -> None:
    """
    Test that `APPROVE` ends its call frame: the storage write after it
    never runs. A `DEFAULT` frame is used so the write would otherwise
    succeed.
    """
    # Slot 1 would only be written if code after `APPROVE` ran.
    sender_code = APPROVE_ALL + Op.SSTORE(1, 1) + Op.STOP
    sender = pre.deploy_contract(code=sender_code, balance=FUNDS)

    tx = Transaction(
        sender=sender,
        nonce=1,
        frames=[
            # The sender is warm from the start of the transaction.
            Frame.default(
                flags=Spec.APPROVE_EXECUTION_AND_PAYMENT,
                target=sender,
                warm=True,
                code=APPROVE_ALL,
            ),
        ],
    ).resolve_frames(fork)

    state_test(
        pre=pre,
        tx=tx,
        post={sender: Account(nonce=2, storage={})},
    )


@pytest.mark.parametrize(
    "offset,length",
    [
        pytest.param(0, 32, id="one_word"),
        pytest.param(0x100, 0x40, id="offset_region"),
        pytest.param(0, 0x4000, id="large_region"),
    ],
)
@pytest.mark.parametrize(
    "budget_delta",
    [
        pytest.param(0, id="exact"),
        pytest.param(-1, id="one_short", marks=pytest.mark.exception_test),
    ],
)
def test_approve_memory_expansion_gas(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    offset: int,
    length: int,
    budget_delta: int,
) -> None:
    """
    Test that `APPROVE` charges memory expansion for its return-data
    region and no base cost: the exact budget succeeds, one gas less
    halts the `VERIFY` frame and invalidates the transaction.
    """
    sender_code = Op.APPROVE(
        offset,
        length,
        Spec.APPROVE_EXECUTION_AND_PAYMENT,
        new_memory_size=offset + length,
    )
    sender = pre.deploy_contract(code=sender_code, balance=FUNDS)

    tx = Transaction(
        sender=sender,
        nonce=1,
        frames=[Frame.verify(code=sender_code, gas_limit_delta=budget_delta)],
        error=(
            TransactionException.TYPE_6_INVALID_FRAME_EXECUTION
            if budget_delta
            else None
        ),
    ).resolve_frames(fork)

    state_test(
        pre=pre,
        tx=tx,
        post={sender: Account(nonce=1 if budget_delta else 2)},
    )


@pytest.mark.parametrize(
    "mode,approves",
    [
        pytest.param(Spec.MODE_VERIFY, True, id="verify_frame"),
        pytest.param(
            Spec.MODE_DEFAULT,
            False,
            id="default_frame",
            marks=pytest.mark.exception_test,
        ),
        pytest.param(
            Spec.MODE_SENDER,
            False,
            id="sender_frame",
            marks=pytest.mark.exception_test,
        ),
    ],
)
def test_default_code_approves_only_in_verify_frame(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    mode: int,
    approves: bool,
) -> None:
    """
    Test that a codeless payer's default code approves payment only in
    a `VERIFY` frame. In a `DEFAULT` or `SENDER` frame it returns like
    empty code, so no payer is set and the transaction is invalid.
    """
    sender = pre.fund_eoa()
    payer = pre.fund_eoa(amount=FUNDS)

    tx = Transaction(
        sender=sender,
        frames=[
            Frame.proof(sender),
            Frame.proof(payer),
            Frame.verify(flags=Spec.APPROVE_EXECUTION),
            Frame(mode=mode, flags=Spec.APPROVE_PAYMENT, target=payer),
        ],
        error=(
            None
            if approves
            else TransactionException.TYPE_6_INVALID_FRAME_EXECUTION
        ),
    ).resolve_frames(fork, payer=payer)

    state_test(
        pre=pre,
        tx=tx,
        post={sender: Account(nonce=1 if approves else 0)},
    )


@pytest.mark.parametrize(
    "mode,value",
    [
        pytest.param(Spec.MODE_DEFAULT, 0, id="default_frame"),
        pytest.param(Spec.MODE_SENDER, 0, id="sender_frame"),
        pytest.param(Spec.MODE_SENDER, 1, id="sender_frame_with_value"),
    ],
)
def test_default_code_takes_data_outside_verify_frame(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    mode: int,
    value: int,
) -> None:
    """
    Test that a `DEFAULT` or `SENDER` frame carrying data to a codeless
    account succeeds, as a call to empty code does: only a `VERIFY`
    frame's default code requires empty data.
    """
    sender = pre.fund_eoa()
    recipient = pre.fund_eoa(amount=1)

    tx = Transaction(
        sender=sender,
        frames=[
            Frame.verify(),
            Frame(
                mode=mode,
                target=recipient,
                value=value,
                data=Bytes(b"\x01"),
                gas_limit_delta=0,
            ),
        ],
    ).resolve_frames(fork)

    state_test(
        pre=pre,
        tx=tx,
        post={
            sender: Account(nonce=1),
            recipient: Account(balance=1 + value),
        },
    )


def test_max_cost_collected_at_payment_approval(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
) -> None:
    """
    Test that `max_cost`, the base fee plus the full tip on `max_gas`,
    leaves the payer when it approves payment: a later frame reads the
    reduced balance.
    """
    sender = pre.fund_eoa()
    payer = pre.fund_eoa(amount=FUNDS)
    probe_code = Op.SSTORE(0, Op.BALANCE(payer)) + Op.STOP
    probe = pre.deploy_contract(code=probe_code)

    tx = Transaction(
        sender=sender,
        max_priority_fee_per_gas=PRIORITY_FEE,
        frames=[
            Frame.proof(sender),
            Frame.proof(payer),
            Frame.verify(flags=Spec.APPROVE_EXECUTION),
            Frame.verify(flags=Spec.APPROVE_PAYMENT, target=payer),
            Frame.default(
                target=probe,
                pin_gas=False,
                state_gas_used=probe_code.state_cost(fork),
            ),
        ],
    ).resolve_frames(fork, payer=payer)
    assert tx.frames is not None
    assert tx.max_fee is not None
    max_cost = fee_budget(
        fork,
        sender,
        tx.frames,
        max_priority_fee_per_gas=PRIORITY_FEE,
        max_fee=int(tx.max_fee),
    ).max_cost

    state_test(
        env=Environment(base_fee_per_gas=BASE_FEE),
        pre=pre,
        tx=tx,
        post={
            sender: Account(nonce=1, balance_change=0),
            probe: Account(storage={0: FUNDS - max_cost}),
        },
    )


def test_max_cost_collected_within_approving_frame(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
) -> None:
    """
    Test that `max_cost` leaves the payer within the approving frame: a
    self-call approves payment and returns, then its caller reads the
    reduced balance.
    """
    call_self = Op.CALL(
        gas=Op.GAS, address=Op.ADDRESS, args_offset=0, args_size=1
    )
    # Slot 0 records the self-call's result plus one, slot 1 the balance
    # its caller reads after it returns.
    record = Op.SSTORE(0, Op.ADD(1, call_self)) + Op.SSTORE(1, Op.SELFBALANCE)
    # The frame supplies no calldata, the self-call one byte.
    sender_code = Conditional(
        condition=Op.CALLDATASIZE,
        if_true=APPROVE_ALL,
        if_false=record + Op.STOP,
    )
    sender = pre.deploy_contract(code=sender_code, balance=FUNDS)

    tx = Transaction(
        sender=sender,
        nonce=1,
        max_priority_fee_per_gas=PRIORITY_FEE,
        frames=[
            Frame.default(
                flags=Spec.APPROVE_EXECUTION_AND_PAYMENT,
                target=sender,
                gas_limit=FRAME_GAS,
                pin_gas=False,
                state_gas_used=record.state_cost(fork),
            ),
        ],
    ).resolve_frames(fork)
    assert tx.frames is not None
    assert tx.max_fee is not None
    max_cost = fee_budget(
        fork,
        sender,
        tx.frames,
        max_priority_fee_per_gas=PRIORITY_FEE,
        max_fee=int(tx.max_fee),
    ).max_cost

    state_test(
        env=Environment(base_fee_per_gas=BASE_FEE),
        pre=pre,
        tx=tx,
        post={
            sender: Account(nonce=2, storage={0: 2, 1: FUNDS - max_cost}),
        },
    )


def test_sender_creation_shortfall_halts_payment_approval(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
) -> None:
    """
    Test the new-account charge for an absent sender when a sponsor
    approves payment. The sponsor's self-call halts without approving when
    the frame's state budget and the gas forwarded to the call are short
    of it together, whatever the sponsor still holds. A second sponsor's
    approval succeeds.
    """
    # No opcode makes this charge: `APPROVE` creates the sender, priced
    # as `NEW_ACCOUNT` (the state gas of one new account).
    new_account_gas = fork.gas_costs().NEW_ACCOUNT
    sender = pre.fund_eoa(amount=0)
    # Execution gas the sponsor forwards to its approving self-call,
    # whose consumed gas it records in slot 0.
    inner_call_gas = 50_000
    call = Op.CALL(gas=inner_call_gas, address=Op.ADDRESS, address_warm=True)
    measure = CodeGasMeasure(code=call, extra_stack_items=1, sstore_key=0)
    # The frame supplies calldata, the self-call none.
    sponsor_code = Conditional(
        condition=Op.CALLDATASIZE,
        if_true=measure + Op.STOP,
        if_false=Op.APPROVE(0, 0, Spec.APPROVE_PAYMENT),
    )
    # The sponsor records the self-call's gas over a canary, a write that
    # creates no state, so the sender's creation is the only state charge
    # in the sponsor's frame.
    sponsor = pre.deploy_contract(
        code=sponsor_code, balance=FUNDS, storage={0: 0xDEAD}
    )
    second_payer = pre.fund_eoa(amount=FUNDS)

    tx = Transaction(
        sender=sender,
        frames=[
            Frame.proof(sender),
            Frame.proof(second_payer),
            Frame.verify(flags=Spec.APPROVE_EXECUTION),
            # The gas forwarded to the self-call would cover the rest of
            # the creation, had the call not run any code: it halts and
            # approves nothing, so the frame reports no state gas.
            Frame.default(
                flags=Spec.APPROVE_PAYMENT,
                target=sponsor,
                data=Bytes(b"\x01"),
                gas_limit=FRAME_GAS,
                state_gas_limit=new_account_gas - inner_call_gas,
                pin_gas=False,
                state_gas_used=0,
            ),
            # Exactly the creation: the approval succeeds, which it could
            # not had the sponsor set the payer, and reports the creation
            # as its state gas.
            Frame.verify(
                flags=Spec.APPROVE_PAYMENT,
                target=second_payer,
                state_gas_limit=new_account_gas,
                state_gas_used=new_account_gas,
            ),
        ],
    ).resolve_frames(fork, payer=second_payer)

    state_test(
        pre=pre,
        tx=tx,
        post={
            sender: Account(nonce=1),
            # The self-call halts, consuming all the gas it was given (a
            # revert would return it), and the sponsor keeps its balance.
            sponsor: Account(
                nonce=1,
                balance=FUNDS,
                storage={0: call.gas_cost(fork) + inner_call_gas},
            ),
        },
    )


# Deploying the sender with a custom nonce mutates the shared pre-alloc.
@pytest.mark.pre_alloc_mutable
@pytest.mark.parametrize(
    "nonce_room",
    [
        pytest.param(1, id="nonce_below_max"),
        pytest.param(0, id="nonce_at_max", marks=pytest.mark.exception_test),
    ],
)
@pytest.mark.parametrize(
    "payer",
    [
        pytest.param("sender", id="sender_pays"),
        pytest.param("contract_sponsor", id="contract_sponsor_pays"),
        pytest.param("default_code_sponsor", id="default_code_sponsor_pays"),
    ],
)
@pytest.mark.parametrize(
    "initcode_reverts",
    [
        pytest.param(False, id="initcode_succeeds"),
        # A creation whose initcode reverts still increments the nonce.
        pytest.param(True, id="initcode_reverts"),
    ],
)
@pytest.mark.with_all_create_opcodes
@pytest.mark.with_all_frame_modes(
    # A proof frame runs its verifier in the pure context, where
    # `APPROVE` always halts.
    selector=lambda frame_mode: frame_mode != FrameMode.PROOF
)
@pytest.mark.filter_combinations(
    lambda payer, frame_mode, **_: not (
        (payer == "sender" and frame_mode == FrameMode.SENDER)
        or (payer == "default_code_sponsor" and frame_mode != FrameMode.VERIFY)
    ),
    reason=(
        "a sender frame needs execution already approved, so the sender "
        "cannot approve its own execution there, and the default code "
        "approves only in a verify frame"
    ),
)
def test_payment_approval_at_max_sender_nonce(
    state_test: StateTestFiller,
    pre: Alloc,
    payer: str,
    frame_mode: FrameMode,
    create_opcode: Op,
    initcode_reverts: bool,
    nonce_room: int,
) -> None:
    """
    Test that a payment approval halts once the sender's nonce is
    `2**64 - 1`, which the sender reaches by creating a contract in an
    earlier frame, with each create opcode and whether or not the
    initcode reverts. One nonce lower, the approval takes the nonce to
    that bound.

    The approval comes from the sender, from a sponsor's code, or from
    the default code of a sponsor without code, in a frame of each mode
    that can carry it. Outside a `VERIFY` frame the halt leaves the
    transaction without a payer, which invalidates it too.
    """
    nonce = 2**64 - 2 - nonce_room
    sender_scope = (
        Spec.APPROVE_EXECUTION_AND_PAYMENT
        if payer == "sender"
        else Spec.APPROVE_EXECUTION
    )
    initcode = bytes(Op.REVERT(0, 0)) if initcode_reverts else b""
    if create_opcode == Op.CREATE:
        create = Op.CREATE(0, 0, len(initcode))
    elif create_opcode == Op.CREATE2:
        create = Op.CREATE2(0, 0, len(initcode), 0)
    else:
        raise ValueError(f"unknown create_opcode: {create_opcode!r}")
    # Called with data, the sender creates a contract, which increments
    # its own nonce, and called without, it approves.
    sender = pre.deploy_contract(
        code=Conditional(
            condition=Op.CALLDATASIZE,
            if_true=Om.MSTORE(initcode, 0) + Op.POP(create) + Op.STOP,
            if_false=Op.APPROVE(0, 0, sender_scope),
        ),
        balance=FUNDS,
        nonce=nonce,
    )
    created = compute_create_address(
        address=sender,
        nonce=nonce,
        salt=0,
        initcode=initcode,
        opcode=create_opcode,
    )
    if payer == "sender":
        sponsor = None
        frames = [
            Frame.default(data=Bytes(b"\x01")),
            Frame(mode=frame_mode, flags=Spec.APPROVE_EXECUTION_AND_PAYMENT),
        ]
    elif payer in ("contract_sponsor", "default_code_sponsor"):
        if payer == "contract_sponsor":
            sponsor = pre.deploy_contract(
                code=Op.APPROVE(0, 0, Spec.APPROVE_PAYMENT), balance=FUNDS
            )
            proofs = []
        else:
            sponsor = pre.fund_eoa(amount=FUNDS)
            proofs = [Frame.proof(sponsor)]
        frames = [
            *proofs,
            Frame.verify(flags=Spec.APPROVE_EXECUTION),
            Frame.sender(data=Bytes(b"\x01")),
            Frame(
                mode=frame_mode,
                flags=Spec.APPROVE_PAYMENT,
                target=sponsor,
            ),
        ]
    else:
        raise ValueError(f"unknown payer: {payer}")
    tx = Transaction(
        sender=sender,
        nonce=nonce,
        frames=frames,
        error=(
            None
            if nonce_room
            else TransactionException.TYPE_6_INVALID_FRAME_EXECUTION
        ),
    )

    post = {
        sender: Account(nonce=2**64 - 1 if nonce_room else nonce),
        created: (
            Account(nonce=1)
            if nonce_room and not initcode_reverts
            else Account.NONEXISTENT
        ),
    }
    if sponsor is not None and not nonce_room:
        # The sponsor approves nothing, so it pays nothing.
        post[sponsor] = Account(balance=FUNDS)

    state_test(pre=pre, tx=tx, post=post)


# Deploying the sender with a custom nonce mutates the shared pre-alloc.
@pytest.mark.pre_alloc_mutable
def test_payment_reapproval_at_max_sender_nonce_reverts(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
) -> None:
    """
    Test that a payment approval after payment is approved reverts even
    once the sender's nonce is `2**64 - 1`: the payer check comes
    before the nonce check that would halt.
    """
    nonce = 2**64 - 3
    create = Op.POP(Op.CREATE(0, 0, 0))
    # Called with data, the sender creates a contract, which increments
    # its own nonce, and called without, it approves.
    sender = pre.deploy_contract(
        code=Conditional(
            condition=Op.CALLDATASIZE,
            if_true=create + Op.STOP,
            if_false=Op.APPROVE(0, 0, Spec.APPROVE_EXECUTION_AND_PAYMENT),
        ),
        balance=FUNDS,
        nonce=nonce,
    )
    sponsor_code = Op.APPROVE(0, 0, Spec.APPROVE_PAYMENT)
    sponsor = pre.deploy_contract(code=sponsor_code, balance=FUNDS)

    tx = Transaction(
        sender=sender,
        nonce=nonce,
        frames=[
            # The approval takes the nonce to one below its maximum, and
            # the creation to its maximum.
            Frame.verify(pin_gas=False),
            Frame.sender(
                data=Bytes(b"\x01"),
                pin_gas=False,
                state_gas_used=create.state_cost(fork),
            ),
            # A revert returns the frame's unused gas, which a halt
            # would consume.
            Frame.default(
                target=sponsor,
                flags=Spec.APPROVE_PAYMENT,
                code=sponsor_code,
                outcome=FrameOutcome.REVERT,
            ),
        ],
    ).resolve_frames(fork)

    state_test(
        pre=pre,
        tx=tx,
        post={
            sender: Account(nonce=2**64 - 1),
            compute_create_address(address=sender, nonce=nonce + 1): Account(
                nonce=1
            ),
            sponsor: Account(balance=FUNDS),
        },
    )


@pytest.mark.parametrize(
    "approver_is_target,scope",
    [
        pytest.param(True, Spec.APPROVE_PAYMENT, id="allowed_approval"),
        pytest.param(False, Spec.APPROVE_PAYMENT, id="caller_not_target"),
        pytest.param(True, Spec.ATOMIC_BATCH_FLAG, id="scope_beyond_mask"),
        pytest.param(True, Spec.APPROVE_EXECUTION, id="scope_not_allowed"),
    ],
)
@pytest.mark.with_all_frame_modes(
    # `APPROVE` may write in the static context of a `VERIFY` frame, and
    # a proof frame runs its verifier in the pure context, where
    # `APPROVE` always halts.
    selector=lambda frame_mode: frame_mode
    not in (FrameMode.PROOF, FrameMode.VERIFY)
)
def test_static_payment_approval_halts_outside_verify_frame(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    approver_is_target: bool,
    scope: int,
    frame_mode: FrameMode,
) -> None:
    """
    Test that `APPROVE` in a static context of a frame that is not a
    `VERIFY` frame halts, ahead of the target and scope checks that
    would revert: the sponsor's static call consumes all its gas and
    approves nothing, so a second payer approves payment.
    """
    # The sender exists, so no approval creates it.
    sender = pre.fund_eoa()
    approval = Op.APPROVE(0, 0, scope)
    # Execution gas the sponsor forwards to the approving static call,
    # whose consumed gas it records in slot 0.
    inner_call_gas = 50_000
    if approver_is_target:
        call = Op.STATICCALL(
            gas=inner_call_gas, address=Op.ADDRESS, address_warm=True
        )
    else:
        call = Op.STATICCALL(
            gas=inner_call_gas, address=pre.deploy_contract(code=approval)
        )
    measure = CodeGasMeasure(code=call, extra_stack_items=1, sstore_key=0)
    # The frame supplies calldata, a self-call none.
    sponsor_code = Conditional(
        condition=Op.CALLDATASIZE,
        if_true=measure + Op.STOP,
        if_false=approval,
    )
    # The sponsor records the call's gas over a canary, a write that
    # creates no state.
    sponsor = pre.deploy_contract(
        code=sponsor_code, balance=FUNDS, storage={0: 0xDEAD}
    )
    second_payer = pre.fund_eoa(amount=FUNDS)

    tx = Transaction(
        sender=sender,
        frames=[
            Frame.proof(sender),
            Frame.proof(second_payer),
            Frame.verify(flags=Spec.APPROVE_EXECUTION),
            Frame(
                mode=frame_mode,
                flags=Spec.APPROVE_PAYMENT,
                target=sponsor,
                data=Bytes(b"\x01"),
                gas_limit=FRAME_GAS,
                pin_gas=False,
            ),
            Frame.verify(flags=Spec.APPROVE_PAYMENT, target=second_payer),
        ],
    ).resolve_frames(fork, payer=second_payer)

    state_test(
        pre=pre,
        tx=tx,
        post={
            sender: Account(nonce=1),
            # The static call halts, consuming all the gas it was given
            # (a revert would return it), and the sponsor keeps its
            # balance.
            sponsor: Account(
                balance=FUNDS,
                storage={0: call.gas_cost(fork) + inner_call_gas},
            ),
        },
    )
