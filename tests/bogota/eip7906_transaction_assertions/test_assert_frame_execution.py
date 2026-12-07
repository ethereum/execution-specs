"""
Shape and execution context of `ASSERT` frames (EIP-7906): read-only
trailing frames run by the entry point, the only context the diff
instructions run in, and the approval scope they cannot use.
"""

from typing import Callable

import pytest
from execution_testing import (
    Account,
    Alloc,
    Bytecode,
    Fork,
    Frame,
    FrameReceipt,
    Op,
    StateTestFiller,
    Transaction,
    TransactionException,
    TransactionReceipt,
    add_kzg_version,
)

from tests.bogota.eip8141_frame_transactions.spec import Spec as Spec8141

from .helpers import (
    FUNDS,
    MARKER,
    SLOT_A,
    SLOT_B,
    SLOT_MARKER,
    assert_frame,
    assertion_transaction,
    body_frame,
    expect_eq,
    frame_gas,
    measured_gas,
    probe_overhead,
    reverted_body_receipts,
    success_receipts,
)
from .spec import Spec, ref_spec_7906

REFERENCE_SPEC_GIT_PATH = ref_spec_7906.git_path
REFERENCE_SPEC_VERSION = ref_spec_7906.version

pytestmark = pytest.mark.valid_from("EIP7906")

DIFF_INSTRUCTIONS = [
    pytest.param(Op.TXTRACE(Spec.TXTRACE_BALANCES_CHANGED, 0), id="txtrace"),
    pytest.param(Op.EVENTDATACOPY(0, 0, 0, 0), id="eventdatacopy"),
]
"""One minimal use of each diff instruction."""

EVENT_WORD = 0x7906
"""The data word a body event carries."""


def test_assert_frame_success_commits_body(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
) -> None:
    """
    Commit the execution body when the trailing `ASSERT` frame
    succeeds: the assertion observes the body's single slot change and
    accepts it.
    """
    sender = pre.fund_eoa()
    writer = pre.deploy_contract(code=Op.SSTORE(SLOT_A, 1) + Op.STOP)
    assertion = pre.deploy_contract(
        code=expect_eq(Op.TXTRACE(Spec.TXTRACE_SLOTS_CHANGED, 0), 1) + Op.STOP
    )

    state_test(
        pre=pre,
        tx=assertion_transaction(
            fork,
            sender,
            body=[body_frame(fork, target=writer)],
            assertion=assertion,
            frame_receipts=success_receipts(3),
        ),
        post={
            sender: Account(nonce=1),
            writer: Account(storage={SLOT_A: 1}),
        },
    )


@pytest.mark.parametrize(
    "violation",
    [
        pytest.param(Op.SSTORE(SLOT_B, 1), id="sstore"),
        pytest.param(Op.TSTORE(SLOT_B, 1), id="tstore"),
        pytest.param(Op.LOG0(0, 0), id="log"),
        pytest.param(Op.CREATE(0, 0, 0), id="create"),
        pytest.param(
            Op.APPROVE(0, 0, Spec8141.APPROVE_EXECUTION_AND_PAYMENT),
            id="approve",
        ),
        pytest.param(
            # The lowest flag bit outside the approval scope mask.
            Op.APPROVE(0, 0, Spec8141.ATOMIC_BATCH_FLAG),
            id="approve_scope_beyond_mask",
        ),
    ],
)
def test_assert_frame_is_static(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    violation: Bytecode,
) -> None:
    """
    Execute the `ASSERT` frame as a `STATICCALL`: any state-changing
    instruction halts it exceptionally, consuming its budget, `APPROVE`
    included, since the `VERIFY` frames' approval exception is not
    granted here. The halt reverts the body like any other assertion
    failure.
    """
    sender = pre.fund_eoa()
    writer = pre.deploy_contract(code=Op.SSTORE(SLOT_A, 1) + Op.STOP)
    assertion = pre.deploy_contract(code=violation + Op.STOP)

    state_test(
        pre=pre,
        tx=assertion_transaction(
            fork,
            sender,
            body=[body_frame(fork, target=writer)],
            assertion=assertion,
            frame_receipts=reverted_body_receipts(
                fork, 1, assertion_halts=True
            ),
        ),
        post={
            sender: Account(nonce=1),
            writer: Account(storage={SLOT_A: 0}),
            assertion: Account(storage={SLOT_B: 0}),
        },
    )


def test_assert_frame_nested_approve_halts(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
) -> None:
    """
    Halt `APPROVE` reached through a call from an `ASSERT` frame's
    target: the static violation precedes the caller check that would
    revert, so the callee consumes all the gas it was given.
    """
    sender = pre.fund_eoa()
    writer = pre.deploy_contract(code=Op.SSTORE(SLOT_A, 1) + Op.STOP)
    approver = pre.deploy_contract(
        code=Op.APPROVE(0, 0, Spec8141.APPROVE_EXECUTION_AND_PAYMENT)
    )
    callee_gas = 100_000
    probe = Op.CALL(gas=callee_gas, address=approver)
    assertion = pre.deploy_contract(
        code=expect_eq(
            measured_gas(probe),
            Op.CALL.with_metadata(
                address_warm=False, inner_call_cost=callee_gas
            ).gas_cost(fork)
            + probe_overhead(fork, probe),
        )
        + Op.STOP
    )

    state_test(
        pre=pre,
        tx=assertion_transaction(
            fork,
            sender,
            body=[body_frame(fork, target=writer)],
            assertion=assertion,
            frame_receipts=success_receipts(3),
        ),
        post={
            sender: Account(nonce=1),
            writer: Account(storage={SLOT_A: 1}),
        },
    )


def test_assert_frame_caller_and_origin(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
) -> None:
    """
    Execute an `ASSERT` frame as `ENTRY_POINT`, like `DEFAULT` and
    `VERIFY` frames: both the caller and the origin the frame observes
    are the entry point, not the sender.
    """
    sender = pre.fund_eoa()
    writer = pre.deploy_contract(code=Op.SSTORE(SLOT_A, 1) + Op.STOP)
    assertion = pre.deploy_contract(
        code=expect_eq(Op.CALLER, Spec8141.ENTRY_POINT)
        + expect_eq(Op.ORIGIN, Spec8141.ENTRY_POINT)
        + Op.STOP
    )

    state_test(
        pre=pre,
        tx=assertion_transaction(
            fork,
            sender,
            body=[body_frame(fork, target=writer)],
            assertion=assertion,
            frame_receipts=success_receipts(3),
        ),
        post={
            sender: Account(nonce=1),
            writer: Account(storage={SLOT_A: 1}),
        },
    )


def test_assert_frame_codeless_target(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
) -> None:
    """
    Run an `ASSERT` frame targeting an account without code like a
    `DEFAULT` frame would: the call has nothing to execute and
    succeeds, so the body commits.
    """
    sender = pre.fund_eoa()
    writer = pre.deploy_contract(code=Op.SSTORE(SLOT_A, 1) + Op.STOP)
    codeless = pre.fund_eoa(amount=0)

    state_test(
        pre=pre,
        tx=assertion_transaction(
            fork,
            sender,
            body=[body_frame(fork, target=writer)],
            assertion=codeless,
            frame_receipts=success_receipts(3),
        ),
        post={
            sender: Account(nonce=1),
            writer: Account(storage={SLOT_A: 1}),
        },
    )


@pytest.mark.parametrize(
    "scope",
    [
        pytest.param(Spec8141.APPROVE_PAYMENT, id="payment_scope"),
        pytest.param(Spec8141.APPROVE_EXECUTION, id="execution_scope"),
        pytest.param(Spec8141.APPROVE_EXECUTION_AND_PAYMENT, id="full_scope"),
    ],
)
def test_assert_frame_approval_scope_is_inert(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    scope: int,
) -> None:
    """
    Run an `ASSERT` frame carrying an approval scope on the codeless
    sender like any other `ASSERT` frame: the default code runs only
    in `VERIFY` frames, so the frame succeeds without approving
    anything and the body commits.
    """
    sender = pre.fund_eoa()
    writer = pre.deploy_contract(code=Op.SSTORE(SLOT_A, 1) + Op.STOP)

    state_test(
        pre=pre,
        tx=Transaction(
            sender=sender,
            frames=[
                Frame.verify(),
                body_frame(fork, target=writer),
                assert_frame(fork, flags=scope),
            ],
            expected_receipt=TransactionReceipt(
                payer=sender, frame_receipts=success_receipts(3)
            ),
        ),
        post={
            sender: Account(nonce=1),
            writer: Account(storage={SLOT_A: 1}),
        },
    )


def test_assert_frame_approval_scope_does_not_lift_static(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
) -> None:
    """
    Halt `APPROVE` in an `ASSERT` frame whose flags carry the payment
    scope it requests: the scope grants no exception to the static
    context, so the would-be sponsor never becomes the payer.
    """
    sender = pre.fund_eoa(amount=FUNDS)
    sponsor = pre.deploy_contract(
        code=Op.APPROVE(0, 0, Spec8141.APPROVE_PAYMENT), balance=FUNDS
    )
    writer = pre.deploy_contract(code=Op.SSTORE(SLOT_A, 1) + Op.STOP)

    state_test(
        pre=pre,
        tx=Transaction(
            sender=sender,
            frames=[
                Frame.verify(),
                body_frame(fork, target=writer),
                assert_frame(
                    fork, target=sponsor, flags=Spec8141.APPROVE_PAYMENT
                ),
            ],
            expected_receipt=TransactionReceipt(
                payer=sender,
                frame_receipts=reverted_body_receipts(
                    fork, 1, assertion_halts=True
                ),
            ),
        ),
        post={
            sender: Account(nonce=1),
            sponsor: Account(balance=FUNDS),
            writer: Account(storage={SLOT_A: 0}),
        },
    )


def test_frameparam_reads_assert_mode(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
) -> None:
    """
    Report an `ASSERT` frame's mode through `FRAMEPARAM`, read by an
    earlier frame and by the `ASSERT` frame itself, and tell it apart
    from the mode of the sender's proof frame.
    """
    sender = pre.fund_eoa()
    # The sender's proof frame, the `VERIFY` frame and the body frame
    # precede the `ASSERT` frame.
    proof_index = 0
    assert_index = 3
    proof_mode = Op.FRAMEPARAM(proof_index, Spec8141.FRAMEPARAM_MODE)
    assert_mode = Op.FRAMEPARAM(assert_index, Spec8141.FRAMEPARAM_MODE)
    recorder = pre.deploy_contract(
        code=Op.SSTORE(SLOT_A, assert_mode)
        + Op.SSTORE(SLOT_B, proof_mode)
        + Op.STOP
    )
    assertion = pre.deploy_contract(
        code=expect_eq(assert_mode, Spec.MODE_ASSERT)
        + expect_eq(proof_mode, Spec8141.MODE_PROOF)
        + Op.STOP
    )

    state_test(
        pre=pre,
        tx=assertion_transaction(
            fork,
            sender,
            body=[body_frame(fork, target=recorder)],
            assertion=assertion,
            frame_receipts=success_receipts(3),
        ),
        post={
            sender: Account(nonce=1),
            recorder: Account(
                storage={
                    SLOT_A: Spec.MODE_ASSERT,
                    SLOT_B: Spec8141.MODE_PROOF,
                }
            ),
        },
    )


def test_blobhash_in_assert_frame(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
) -> None:
    """
    Return the transaction's blob versioned hashes through `BLOBHASH` in
    an `ASSERT` frame, as EIP-8141 does in every frame: the assertion
    accepts the body only when each index returns its hash and the index
    past the last one returns zero.
    """
    sender = pre.fund_eoa()
    blob_versioned_hashes = add_kzg_version([1, 2], 1)
    writer = pre.deploy_contract(code=Op.SSTORE(SLOT_A, 1) + Op.STOP)
    assertion_code = expect_eq(Op.BLOBHASH(len(blob_versioned_hashes)), 0)
    for index, blob_hash in enumerate(blob_versioned_hashes):
        assertion_code += expect_eq(Op.BLOBHASH(index), blob_hash)
    assertion = pre.deploy_contract(code=assertion_code + Op.STOP)

    state_test(
        pre=pre,
        tx=assertion_transaction(
            fork,
            sender,
            body=[body_frame(fork, target=writer)],
            assertion=assertion,
            frame_receipts=success_receipts(3),
            blob_versioned_hashes=blob_versioned_hashes,
        ),
        post={
            sender: Account(nonce=1),
            writer: Account(storage={SLOT_A: 1}),
        },
    )


@pytest.mark.parametrize(
    "call_opcode",
    [
        pytest.param(Op.CALL, id="call"),
        pytest.param(Op.STATICCALL, id="staticcall"),
        pytest.param(Op.DELEGATECALL, id="delegatecall"),
        pytest.param(Op.CALLCODE, id="callcode"),
    ],
)
def test_diff_instructions_in_subcall(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    call_opcode: Op,
) -> None:
    """
    Allow the diff instructions anywhere in an `ASSERT` frame's call
    subtree: a contract the assertion reaches through any call
    instruction reads the same diff on its behalf.
    """
    sender = pre.fund_eoa()
    writer = pre.deploy_contract(
        code=Op.SSTORE(SLOT_A, 1)
        + Op.MSTORE(0, EVENT_WORD)
        + Op.LOG0(0, 32)
        + Op.STOP
    )
    reader = pre.deploy_contract(
        code=Op.MSTORE(0, Op.TXTRACE(Spec.TXTRACE_SLOTS_CHANGED, 0))
        + Op.MSTORE(32, Op.TXTRACE(Spec.TXTRACE_SLOT_AFTER, 0))
        + Op.EVENTDATACOPY(0, 64, 0, 32)
        + Op.RETURN(0, 96)
    )
    assertion = pre.deploy_contract(
        code=expect_eq(
            call_opcode(gas=Op.GAS, address=reader, ret_offset=0, ret_size=96),
            1,
        )
        + expect_eq(Op.MLOAD(0), 1)
        + expect_eq(Op.MLOAD(32), 1)
        + expect_eq(Op.MLOAD(64), EVENT_WORD)
        + Op.STOP
    )

    state_test(
        pre=pre,
        tx=assertion_transaction(
            fork,
            sender,
            body=[body_frame(fork, target=writer)],
            assertion=assertion,
            frame_receipts=success_receipts(3),
        ),
        post={
            sender: Account(nonce=1),
            writer: Account(storage={SLOT_A: 1}),
        },
    )


@pytest.mark.parametrize("instruction", DIFF_INSTRUCTIONS)
@pytest.mark.parametrize(
    "frame_builder",
    [
        pytest.param(Frame.sender, id="sender_frame"),
        pytest.param(Frame.default, id="default_frame"),
    ],
)
def test_diff_instructions_outside_assert(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    instruction: Bytecode,
    frame_builder: Callable[..., Frame],
) -> None:
    """
    Halt the diff instructions exceptionally in a `SENDER` or `DEFAULT`
    frame, consuming its budget: the probe's marker write is discarded
    with the failed frame, which does not invalidate the transaction.
    """
    sender = pre.fund_eoa()
    probe = pre.deploy_contract(
        code=Op.SSTORE(SLOT_MARKER, MARKER) + instruction + Op.STOP
    )

    state_test(
        pre=pre,
        tx=Transaction(
            sender=sender,
            frames=[
                Frame.verify(),
                frame_builder(target=probe, gas_limit=frame_gas(fork)),
            ],
            expected_receipt=TransactionReceipt(
                payer=sender,
                frame_receipts=[
                    FrameReceipt(status=Spec8141.STATUS_SUCCESS),
                    FrameReceipt(
                        status=Spec8141.STATUS_FAILURE,
                        gas_used=frame_gas(fork),
                    ),
                ],
            ),
        ),
        post={
            sender: Account(nonce=1),
            probe: Account(storage={SLOT_MARKER: 0}),
        },
    )


@pytest.mark.parametrize("instruction", DIFF_INSTRUCTIONS)
@pytest.mark.frame_tx_incompatible
def test_diff_instructions_in_legacy_transaction(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    instruction: Bytecode,
) -> None:
    """
    Halt the diff instructions exceptionally in a transaction that is
    not a frame transaction, which has no `ASSERT` frame to run in,
    consuming the transaction's gas.
    """
    sender = pre.fund_eoa()
    probe = pre.deploy_contract(
        code=Op.SSTORE(SLOT_MARKER, MARKER) + instruction + Op.STOP
    )
    gas_limit = frame_gas(fork)

    state_test(
        pre=pre,
        tx=Transaction(
            sender=sender,
            to=probe,
            gas_limit=gas_limit,
            expected_receipt=TransactionReceipt(cumulative_gas_used=gas_limit),
        ),
        post={probe: Account(storage={SLOT_MARKER: 0})},
    )


@pytest.mark.exception_test
@pytest.mark.parametrize("instruction", DIFF_INSTRUCTIONS)
def test_diff_instructions_in_verify_frame(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    instruction: Bytecode,
) -> None:
    """
    Halt the diff instructions in a `VERIFY` frame, which invalidates
    the transaction like any failed `VERIFY` frame.
    """
    sender = pre.fund_eoa(amount=FUNDS)
    payer = pre.deploy_contract(
        code=instruction + Op.APPROVE(0, 0, Spec8141.APPROVE_PAYMENT),
        balance=FUNDS,
    )
    tx = Transaction(
        sender=sender,
        frames=[
            Frame.verify(flags=Spec8141.APPROVE_EXECUTION),
            Frame.verify(target=payer, flags=Spec8141.APPROVE_PAYMENT),
        ],
        error=TransactionException.TYPE_6_INVALID_FRAME_EXECUTION,
    )
    state_test(pre=pre, tx=tx, post={sender: Account(nonce=0)})


@pytest.mark.exception_test
def test_assert_frame_without_payment(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
) -> None:
    """
    Invalidate a transaction whose only frames are `ASSERT` frames:
    nothing approves payment, so the transaction fails the end-of-frames
    rule regardless of the assertion's outcome.
    """
    sender = pre.fund_eoa()
    assertion = pre.deploy_contract(code=Op.STOP)
    tx = Transaction(
        sender=sender,
        frames=[assert_frame(fork, target=assertion)],
        error=TransactionException.TYPE_6_INVALID_FRAME_EXECUTION,
    )
    state_test(pre=pre, tx=tx, post={})
