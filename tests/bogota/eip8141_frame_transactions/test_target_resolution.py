"""
Target resolution tests for
[EIP-8141: Frame Transaction](https://eips.ethereum.org/EIPS/eip-8141).

A frame runs a top-level call, which dispatches a precompile by
address and follows an EIP-7702 designation; the default code is left
to a `VERIFY` frame whose codeless target is no precompile. A protocol
verifier is claim-only: a frame of any of these modes that targets one
halts. Each case pins the resolution through the frame receipt's
`gas_used`.
"""

from functools import partial
from typing import Callable, Dict, Optional, Tuple

import pytest
from execution_testing import (
    EOA,
    Account,
    Address,
    Alloc,
    BalAccountExpectation,
    BalBalanceChange,
    BlockAccessListExpectation,
    Bytecode,
    DelegationDesignation,
    Environment,
    Fork,
    Frame,
    FrameMode,
    FrameOutcome,
    Op,
    StateTestFiller,
    Transaction,
    TransactionException,
)

from ...prague.eip7702_set_code_tx.helpers import (
    CodeAt,
    place_code_at,
    with_code_at_precompile,
)
from .helpers import (
    APPROVE_ALL,
    BASE_FEE,
    floor_padding_code,
    identity_gas,
    with_code_at_verifier,
)
from .proof_helpers import DIGEST, protocol_verifier_proof, signed_digest
from .spec import Spec, ref_spec_8141

REFERENCE_SPEC_GIT_PATH = ref_spec_8141.git_path
REFERENCE_SPEC_VERSION = ref_spec_8141.version

pytestmark = pytest.mark.valid_from("Bogota")

IDENTITY = Address(0x04)
"""The `IDENTITY` precompile, whose gas is a function of its input."""

BN254_ADD = Address(0x06)
"""The `BN254_ADD` precompile, which rejects a point off the curve."""

P256VERIFY = Address(0x100)
"""The `P256VERIFY` precompile, which sits above the low precompiles."""

IN_THE_GAP = Address(0x12)
"""Codeless address between the low precompiles and `P256VERIFY`."""

OFF_THE_CURVE = b"\xff" * 128
"""`BN254_ADD` input that is not a pair of curve points."""

DEFAULT_ACCOUNT = Address(0x8141)
"""Address EIP-8141 reserves for the default code; it holds no code."""

SLOT_CREATED = 0x01
"""Storage slot a worker contract creates."""


@pytest.mark.parametrize(
    "mode",
    [
        pytest.param(Spec.MODE_DEFAULT, id="default_mode"),
        pytest.param(Spec.MODE_SENDER, id="sender_mode"),
        pytest.param(Spec.MODE_VERIFY, id="verify_mode"),
    ],
)
@pytest.mark.parametrize(
    "data",
    [
        pytest.param(b"", id="no_input"),
        pytest.param(b"\x01" * 32, id="one_word"),
        pytest.param(b"\x01" * 33, id="two_words"),
    ],
)
def test_precompile_target(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    mode: int,
    data: bytes,
) -> None:
    """
    Execute the precompile a frame targets, charging the frame its
    input-dependent gas on top of the warm frame-entry access.

    A `VERIFY` frame dispatches it too, rather than reading the empty
    code hash a precompile account carries as the default code's cue.
    """
    sender = pre.fund_eoa()
    builders: Dict[int, Callable[..., Frame]] = {
        Spec.MODE_DEFAULT: Frame.default,
        Spec.MODE_SENDER: Frame.sender,
        # Only the default code approves, and the precompile displaces it.
        Spec.MODE_VERIFY: partial(Frame.verify, flags=Spec.APPROVE_NONE),
    }

    tx = Transaction(
        sender=sender,
        frames=[
            Frame.verify(),
            builders[mode](
                target=IDENTITY,
                data=data,
                # The precompiles seed the warm set.
                warm=True,
                execution_gas=identity_gas(fork, data),
            ),
        ],
    ).resolve_frames(fork)

    state_test(pre=pre, tx=tx, post={sender: Account(nonce=1)})


def test_precompile_target_rejecting_its_input(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
) -> None:
    """
    Fail the frame whose targeted precompile rejects its input: the
    rejection halts the frame, which forfeits its whole gas limit.
    """
    sender = pre.fund_eoa()

    tx = Transaction(
        sender=sender,
        frames=[
            Frame.verify(),
            Frame.default(
                target=BN254_ADD,
                data=OFF_THE_CURVE,
                outcome=FrameOutcome.HALT,
            ),
        ],
    ).resolve_frames(fork)

    state_test(pre=pre, tx=tx, post={sender: Account(nonce=1)})


@pytest.mark.exception_test
def test_verify_frame_precompile_rejecting_its_input(
    state_test: StateTestFiller,
    pre: Alloc,
) -> None:
    """
    Reject the transaction whose `VERIFY` frame targets a precompile
    that rejects its input: the dispatched precompile halts the frame,
    and a failed `VERIFY` frame invalidates the transaction where a
    `DEFAULT` frame's failure stays its own.
    """
    sender = pre.fund_eoa()

    tx = Transaction(
        sender=sender,
        frames=[
            Frame.verify(),
            Frame.verify(
                flags=Spec.APPROVE_NONE,
                target=BN254_ADD,
                data=OFF_THE_CURVE,
            ),
        ],
        error=TransactionException.TYPE_6_INVALID_FRAME_EXECUTION,
    )

    # The rejected transaction leaves the sender's nonce untouched.
    state_test(pre=pre, tx=tx, post={sender: Account(nonce=0)})


def test_verify_frame_target_above_the_precompile_gap(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
) -> None:
    """
    Dispatch `P256VERIFY` for the `VERIFY` frame that targets it: the
    exact set of active precompiles routes the frame, not an address
    range that stops below the gap separating it from the rest.
    """
    sender = pre.fund_eoa()

    tx = Transaction(
        sender=sender,
        frames=[
            Frame.verify(),
            Frame.verify(
                flags=Spec.APPROVE_NONE,
                target=P256VERIFY,
                # The precompiles seed the warm set.
                warm=True,
                execution_gas=fork.gas_costs().PRECOMPILE_P256VERIFY,
            ),
        ],
    ).resolve_frames(fork)

    state_test(pre=pre, tx=tx, post={sender: Account(nonce=1)})


@pytest.mark.exception_test
def test_verify_frame_target_inside_the_precompile_gap(
    state_test: StateTestFiller,
    pre: Alloc,
) -> None:
    """
    Run the default code for a `VERIFY` frame targeting a codeless
    address in the gap below `P256VERIFY`: the default code reverts on
    the frame's empty approval scope, rejecting the transaction. An
    address range spanning the gap would dispatch instead and accept
    it.
    """
    sender = pre.fund_eoa()

    tx = Transaction(
        sender=sender,
        frames=[
            Frame.verify(),
            Frame.verify(flags=Spec.APPROVE_NONE, target=IN_THE_GAP),
        ],
        error=TransactionException.TYPE_6_INVALID_FRAME_EXECUTION,
    )

    # The rejected transaction leaves the sender's nonce untouched.
    state_test(pre=pre, tx=tx, post={sender: Account(nonce=0)})


@pytest.mark.parametrize(
    "warm_delegate",
    [
        pytest.param(False, id="cold_delegate"),
        pytest.param(True, id="warm_delegate"),
    ],
)
@pytest.mark.with_all_delegation_designations
def test_delegated_target_entry_charge(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    warm_delegate: bool,
) -> None:
    """
    Charge the access of a frame target's designated address at frame
    entry, on top of the target's own access, warm or cold.
    """
    sender = pre.fund_eoa()
    delegate = pre.deploy_contract(code=Op.STOP)
    authority = pre.fund_eoa(delegation=delegate)

    # The warming frame accesses the designated address itself, so it
    # pays for the cold access the frame under test then avoids.
    warming_frames = [Frame.default(target=delegate)] if warm_delegate else []

    tx = Transaction(
        sender=sender,
        frames=[
            Frame.verify(),
            *warming_frames,
            Frame.default(
                target=authority,
                delegated=True,
                delegation_warm=warm_delegate,
            ),
        ],
    ).resolve_frames(fork)

    state_test(pre=pre, tx=tx, post={sender: Account(nonce=1)})


TRANSFERRED_VALUE = 10**15
"""Value the `SENDER` frame moves to a target that is not alive."""


@pytest.mark.parametrize(
    "affordable",
    [
        pytest.param(True, id="affordable"),
        pytest.param(False, id="unaffordable"),
    ],
)
def test_dead_target_entry_charge(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    affordable: bool,
) -> None:
    """
    Charge the state gas of reviving a target that is not alive at
    frame entry, from the frame's state gas budget, on top of the
    target's own access charged to its execution gas budget.

    The target has no code, so the frame runs empty code and its
    receipt reports the entry charges alone: the target's access as
    execution gas and the revival as state gas. Given one state gas
    less than the revival charge, the frame never runs: it halts
    exceptionally, forfeiting its whole execution gas budget with zero
    state gas used, the target stays dead, and no transfer log is
    emitted.
    """
    sender = pre.fund_eoa()
    dead = pre.nonexistent_account()

    revival_state_gas = fork.gas_costs().NEW_ACCOUNT
    post: Dict[Address, Optional[Account]] = {
        dead: (
            Account(balance=TRANSFERRED_VALUE)
            if affordable
            else Account.NONEXISTENT
        )
    }

    tx = Transaction(
        sender=sender,
        frames=[
            Frame.verify(),
            Frame.sender(
                target=dead,
                value=TRANSFERRED_VALUE,
                state_gas_limit=(
                    revival_state_gas if affordable else revival_state_gas - 1
                ),
                outcome=FrameOutcome.SUCCESS
                if affordable
                else FrameOutcome.HALT,
                state_gas_used=revival_state_gas if affordable else 0,
            ),
        ],
    ).resolve_frames(fork)

    state_test(pre=pre, tx=tx, post=post)


@pytest.mark.with_all_precompiles
@pytest.mark.with_all_delegation_designations
@with_code_at_precompile
def test_delegated_to_precompile_target(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    precompile: int,
    precompile_code: CodeAt,
) -> None:
    """
    Run no precompile for a frame whose target designates one:
    following a designation disables precompile dispatch, leaving the
    frame to execute the designated address's empty code, whatever
    the precompile's address holds.
    """
    placed = place_code_at(pre, Address(precompile), precompile_code)
    sender = pre.fund_eoa()
    authority = pre.fund_eoa(delegation=Address(precompile))

    tx = Transaction(
        sender=sender,
        frames=[
            Frame.verify(),
            Frame.default(
                target=authority,
                data=b"\x01" * 32,
                delegated=True,
                delegation_warm=True,
            ),
        ],
    ).resolve_frames(fork)

    state_test(
        pre=pre,
        tx=tx,
        post={
            sender: Account(nonce=1),
            authority: Account(storage={}),
            **placed.post,
        },
        expected_block_access_list=BlockAccessListExpectation(
            account_expectations={
                Address(precompile): BalAccountExpectation.empty(),
                **placed.absent_from_bal,
            }
        ),
    )


@pytest.mark.with_all_frame_modes(
    selector=lambda frame_mode: frame_mode
    in (FrameMode.DEFAULT, FrameMode.SENDER)
)
@pytest.mark.parametrize(
    "affordable",
    [
        pytest.param(True, id="affordable"),
        pytest.param(False, id="one_gas_short"),
    ],
)
def test_frame_entry_gas_boundary(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    frame_mode: FrameMode,
    affordable: bool,
) -> None:
    """
    Run a `DEFAULT` or `SENDER` frame budgeted exactly its target's
    entry access, and one budgeted a single gas less.

    The target holds no code, so the entry access is the whole of the
    frame's execution: at the exact budget the frame succeeds having
    spent all of it, and one gas short it halts exceptionally,
    forfeiting the budget. In both modes the failure is the frame's
    own, so the transaction stays valid either way.

    A worker frame ahead of it earns a storage refund, which has to
    survive the failed frame whole: the failure neither wipes the
    refund nor adds to it. The worker spends gas past the calldata
    floor, which would otherwise hide the refund.
    """
    sender = pre.fund_eoa()
    target = pre.fund_eoa(amount=1)

    frames = [
        Frame.verify(),
        Frame(
            mode=frame_mode,
            target=target,
            gas_limit_delta=0 if affordable else -1,
            outcome=FrameOutcome.SUCCESS if affordable else FrameOutcome.HALT,
        ),
    ]
    clear = Op.SSTORE(
        SLOT_CREATED, 0, original_value=1, current_value=1, new_value=0
    )
    # The refund counts in full only while it stays under its cap, a
    # fifth of the gas used. Burning the frames' calldata floor five
    # times over leaves the cap well clear of it, as asserted below.
    worker_code = floor_padding_code(fork, frames * 5) + clear
    worker = pre.deploy_contract(code=worker_code, storage={SLOT_CREATED: 1})
    frames.insert(-1, Frame.default(target=worker, code=worker_code))
    tx = Transaction(sender=sender, frames=frames).resolve_frames(fork)
    settlement = tx.frame_settlement(fork)
    assert settlement.payer_gas_used() > settlement.calldata_floor
    assert settlement.effective_refund == clear.refund(fork)

    state_test(pre=pre, tx=tx, post={sender: Account(nonce=1)})


def test_entry_charge_halt_unrolls_batch(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
) -> None:
    """
    Halt a mid-batch frame on its entry access charge.

    The halt unrolls the batch like any other frame failure: the
    executed frame keeps its status and execution gas with its state
    gas zeroed, the halting frame forfeits its whole budget, and the
    terminator is skipped.
    """
    sender = pre.fund_eoa()
    halting_target = pre.fund_eoa(amount=1)

    worker_code = Op.SSTORE(SLOT_CREATED, 1)
    worker = pre.deploy_contract(code=worker_code)

    tx = Transaction(
        sender=sender,
        frames=[
            Frame.verify(),
            Frame.default(
                flags=Spec.ATOMIC_BATCH_FLAG,
                target=worker,
                code=worker_code,
                outcome=FrameOutcome.UNROLLED,
                gas_limit_delta=0,
                state_gas_limit_delta=0,
            ),
            Frame.default(
                flags=Spec.ATOMIC_BATCH_FLAG,
                target=halting_target,
                outcome=FrameOutcome.HALT,
                gas_limit_delta=-1,
            ),
            Frame.default(
                target=worker,
                code=worker_code,
                outcome=FrameOutcome.SKIPPED,
                gas_limit_delta=0,
            ),
        ],
    ).resolve_frames(fork)

    state_test(
        pre=pre,
        tx=tx,
        post={
            sender: Account(nonce=1),
            # The unroll discarded the worker's write.
            worker: Account(storage={SLOT_CREATED: 0}),
        },
    )


@pytest.mark.parametrize(
    "affordable",
    [
        pytest.param(True, id="affordable"),
        pytest.param(
            False, id="one_gas_short", marks=pytest.mark.exception_test
        ),
    ],
)
def test_default_code_entry_gas_shortfall(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    affordable: bool,
) -> None:
    """
    Approve payment through a sponsor's protocol default code with the
    sponsor's entry access barely affordable, and one gas short of it.

    The entry access is charged before the frame is dispatched, so the
    frame one gas short halts before the default code is evaluated: no
    approval is granted, and a failed `VERIFY` frame invalidates the
    transaction. The affordable case is the control that attributes the
    rejection to the entry charge rather than to the sponsorship shape
    — the same frame, one gas richer, approves and binds the payer.
    """
    sender = pre.fund_eoa()
    payer = pre.fund_eoa()

    tx = Transaction(
        sender=sender,
        frames=[
            Frame.proof(sender),
            Frame.proof(payer),
            Frame.verify(flags=Spec.APPROVE_EXECUTION),
            # The transaction touches the sponsor nowhere else, so
            # this frame pays the cold access.
            Frame.verify(
                flags=Spec.APPROVE_PAYMENT,
                target=payer,
                gas_limit_delta=0 if affordable else -1,
            ),
        ],
        error=(
            None
            if affordable
            else TransactionException.TYPE_6_INVALID_FRAME_EXECUTION
        ),
    ).resolve_frames(fork, payer=payer)

    state_test(
        pre=pre,
        tx=tx,
        post={sender: Account(nonce=1 if affordable else 0)},
    )


@pytest.mark.with_all_precompiles
@pytest.mark.with_all_delegation_designations
@with_code_at_precompile
def test_verify_frame_delegated_to_precompile_target(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    precompile: int,
    precompile_code: CodeAt,
) -> None:
    """
    Follow the designation of a `VERIFY` frame's delegated target
    rather than running the default code: the resolved code is empty,
    as it is for the codeless target that does route to the default
    code, but the target itself holds a designation and so is not
    codeless.

    Deciding the default code from the resolved code hash instead would
    run it here, revert for want of a proof frame proving the target's
    signature, and reject the transaction. Code at the precompile's
    address, which would halt, does not run either.
    """
    placed = place_code_at(
        pre, Address(precompile), precompile_code, code=Op.INVALID
    )
    sender = pre.fund_eoa()
    authority = pre.fund_eoa(delegation=Address(precompile))

    tx = Transaction(
        sender=sender,
        frames=[
            Frame.verify(),
            Frame.verify(
                flags=Spec.APPROVE_NONE,
                target=authority,
                delegated=True,
                delegation_warm=True,
            ),
        ],
    ).resolve_frames(fork)

    state_test(
        pre=pre,
        tx=tx,
        post={sender: Account(nonce=1), **placed.post},
        expected_block_access_list=BlockAccessListExpectation(
            account_expectations={
                Address(precompile): BalAccountExpectation.empty(),
                **placed.absent_from_bal,
            }
        ),
    )


@pytest.mark.parametrize(
    "mode",
    [
        pytest.param(Spec.MODE_DEFAULT, id="default_mode"),
        pytest.param(Spec.MODE_SENDER, id="sender_mode"),
        pytest.param(Spec.MODE_VERIFY, id="verify_mode"),
    ],
)
def test_delegated_to_default_account_target(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    mode: int,
) -> None:
    """
    Follow a frame target's EIP-7702 designation of `DEFAULT_ACCOUNT` as
    any other: charge its cold access, run its empty code, and record it
    in the block access list.

    Running the default code instead would skip that access and that
    entry, and the `VERIFY` frame, which allows no scope, would revert in
    it and reject the transaction.
    """
    sender = pre.fund_eoa()
    # Pin the EIP-7702 designation: the ECDSA-disabled one of EIP-7851
    # would run the default code.
    authority = pre.fund_eoa(
        delegation=DEFAULT_ACCOUNT,
        delegation_designation=DelegationDesignation.ECDSA_ENABLED,
    )
    builders: Dict[int, Callable[..., Frame]] = {
        Spec.MODE_DEFAULT: Frame.default,
        Spec.MODE_SENDER: Frame.sender,
        Spec.MODE_VERIFY: partial(Frame.verify, flags=Spec.APPROVE_NONE),
    }

    tx = Transaction(
        sender=sender,
        frames=[
            Frame.verify(),
            builders[mode](target=authority, delegated=True),
        ],
    ).resolve_frames(fork)

    state_test(
        pre=pre,
        tx=tx,
        post={
            sender: Account(nonce=1),
            DEFAULT_ACCOUNT: Account.NONEXISTENT,
        },
        expected_block_access_list=BlockAccessListExpectation(
            account_expectations={
                DEFAULT_ACCOUNT: BalAccountExpectation.empty(),
            }
        ),
    )


FRAME_BUILDERS: Dict[int, Callable[..., Frame]] = {
    Spec.MODE_DEFAULT: Frame.default,
    Spec.MODE_SENDER: Frame.sender,
}
"""The frame builder of each mode that carries no approval."""


@pytest.mark.with_all_protocol_verifiers
@pytest.mark.parametrize(
    "mode",
    [
        pytest.param(Spec.MODE_DEFAULT, id="default_mode"),
        pytest.param(Spec.MODE_SENDER, id="sender_mode"),
    ],
)
@pytest.mark.parametrize(
    "surplus",
    [
        pytest.param(False, id="entry_access_budget"),
        pytest.param(True, id="surplus_budget"),
    ],
)
@with_code_at_verifier
def test_protocol_verifier_target(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    protocol_verifier: Address,
    mode: int,
    surplus: bool,
    verifier_code: CodeAt,
) -> None:
    """
    Halt the frame that targets a protocol verifier, even with data the
    verifier accepts in a proof frame: a protocol verifier is claim-only.

    The frame forfeits its whole budget. Budgeted its target's entry
    access alone, it would succeed at a codeless account that is not a
    protocol verifier. Code at the verifier's address, which would
    succeed on any budget, does not run.
    """
    placed = place_code_at(pre, protocol_verifier, verifier_code, code=Op.STOP)
    sender = pre.fund_eoa()
    accepted_input = protocol_verifier_proof(
        protocol_verifier, sender, msg=signed_digest(protocol_verifier)
    ).data

    tx = Transaction(
        sender=sender,
        frames=[
            Frame.verify(),
            FRAME_BUILDERS[mode](
                target=protocol_verifier,
                data=accepted_input,
                outcome=FrameOutcome.HALT,
                # Without a delta the frame keeps the default budget,
                # far above its entry access.
                gas_limit_delta=None if surplus else 0,
            ),
        ],
    ).resolve_frames(fork)

    state_test(
        pre=pre,
        tx=tx,
        post={
            sender: Account(nonce=1),
            **placed.post,
        },
        expected_block_access_list=BlockAccessListExpectation(
            account_expectations=placed.absent_from_bal
        ),
    )


@pytest.mark.exception_test
@pytest.mark.with_all_protocol_verifiers
@with_code_at_verifier
def test_verify_frame_protocol_verifier_target(
    state_test: StateTestFiller,
    pre: Alloc,
    protocol_verifier: Address,
    verifier_code: CodeAt,
) -> None:
    """
    Reject the transaction whose `VERIFY` frame targets a protocol
    verifier with data the verifier accepts in a proof frame: the frame
    halts as in any other mode, and a failed `VERIFY` frame invalidates
    the transaction. Code at the verifier's address, which would
    succeed, does not run.
    """
    placed = place_code_at(pre, protocol_verifier, verifier_code, code=Op.STOP)
    sender = pre.fund_eoa()

    tx = Transaction(
        sender=sender,
        frames=[
            Frame.verify(),
            Frame.verify(
                flags=Spec.APPROVE_NONE,
                target=protocol_verifier,
                data=protocol_verifier_proof(
                    protocol_verifier,
                    sender,
                    msg=signed_digest(protocol_verifier),
                ).data,
            ),
        ],
        error=TransactionException.TYPE_6_INVALID_FRAME_EXECUTION,
    )

    # The rejected transaction leaves the sender's nonce untouched.
    state_test(pre=pre, tx=tx, post={sender: Account(nonce=0), **placed.post})


@pytest.mark.with_all_protocol_verifiers
def test_protocol_verifier_target_unrolls_batch(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    protocol_verifier: Address,
) -> None:
    """
    Halt a mid-batch frame on its protocol verifier target.

    The halt unrolls the batch like any other frame failure: the
    executed frame keeps its status and execution gas with its state gas
    zeroed and its write discarded, the terminator is skipped, and the
    frame after the batch runs.
    """
    sender = pre.fund_eoa()

    worker_code = Op.SSTORE(SLOT_CREATED, 1)
    batch_worker = pre.deploy_contract(code=worker_code)
    later_worker = pre.deploy_contract(code=worker_code)

    tx = Transaction(
        sender=sender,
        frames=[
            Frame.verify(),
            Frame.default(
                flags=Spec.ATOMIC_BATCH_FLAG,
                target=batch_worker,
                code=worker_code,
                outcome=FrameOutcome.UNROLLED,
            ),
            Frame.default(
                flags=Spec.ATOMIC_BATCH_FLAG,
                target=protocol_verifier,
                outcome=FrameOutcome.HALT,
            ),
            Frame.default(
                target=batch_worker,
                code=worker_code,
                outcome=FrameOutcome.SKIPPED,
            ),
            Frame.default(target=later_worker, code=worker_code),
        ],
    ).resolve_frames(fork)

    state_test(
        pre=pre,
        tx=tx,
        post={
            sender: Account(nonce=1),
            # The unroll discarded the batch's write.
            batch_worker: Account(storage={SLOT_CREATED: 0}),
            later_worker: Account(storage={SLOT_CREATED: 1}),
        },
    )


@pytest.mark.with_all_protocol_verifiers
@pytest.mark.parametrize(
    "mode,value",
    [
        pytest.param(Spec.MODE_DEFAULT, 0, id="default_mode"),
        pytest.param(Spec.MODE_SENDER, 0, id="sender_mode"),
        pytest.param(Spec.MODE_SENDER, 5, id="sender_mode_with_value"),
    ],
)
@pytest.mark.parametrize(
    "budget",
    ["cold_delegate", "one_gas_short", "warm_delegate"],
)
@pytest.mark.with_all_delegation_designations
@with_code_at_verifier
@pytest.mark.filter_combinations(
    lambda budget, verifier_code, **_: (
        budget == "cold_delegate" or verifier_code == CodeAt.WITHOUT_CODE
    ),
    reason="a frame that halts at entry never reaches the verifier's code",
)
def test_delegated_to_protocol_verifier_target(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    protocol_verifier: Address,
    mode: int,
    value: int,
    budget: str,
    verifier_code: CodeAt,
) -> None:
    """
    Run no code for a frame whose target designates a protocol verifier,
    and charge the designated address's cold access at frame entry.

    Following a designation is no message call to the protocol verifier,
    so the frame succeeds as it does for a designated precompile, and a
    transferred value lands on the target. Outside a proof frame a
    protocol verifier is not warm: the frame halts when its budget covers
    the designated address's warm access only, or its cold access less
    one gas, before it reads the designated account. Code at the
    verifier's address does not run.
    """
    placed = place_code_at(pre, protocol_verifier, verifier_code)
    sender = pre.fund_eoa()
    authority = pre.fund_eoa(amount=1, delegation=protocol_verifier)

    frame: Frame
    if budget == "cold_delegate":
        frame = FRAME_BUILDERS[mode](
            target=authority,
            value=value,
            delegated=True,
            gas_limit_delta=0,
        )
    elif budget == "one_gas_short":
        frame = FRAME_BUILDERS[mode](
            target=authority,
            value=value,
            delegated=True,
            gas_limit_delta=-1,
            outcome=FrameOutcome.HALT,
        )
    elif budget == "warm_delegate":
        frame = FRAME_BUILDERS[mode](
            target=authority,
            value=value,
            gas_limit=fork.frame_entry_gas_calculator()(
                delegated=True, delegation_warm=True
            ),
            outcome=FrameOutcome.HALT,
        )
    else:
        raise ValueError(f"unknown budget: {budget}")
    succeeds = frame.outcome is FrameOutcome.SUCCESS

    tx = Transaction(
        sender=sender, frames=[Frame.verify(), frame]
    ).resolve_frames(fork)

    authority_expectation = BalAccountExpectation.empty()
    if succeeds and value:
        authority_expectation = BalAccountExpectation(
            balance_changes=[
                BalBalanceChange(block_access_index=1, post_balance=1 + value)
            ]
        )
    state_test(
        pre=pre,
        tx=tx,
        post={
            sender: Account(nonce=1),
            authority: Account(
                balance=1 + value if succeeds else 1, storage={}
            ),
            **placed.post,
        },
        expected_block_access_list=BlockAccessListExpectation(
            account_expectations={
                authority: authority_expectation,
                protocol_verifier: (
                    BalAccountExpectation.empty() if succeeds else None
                ),
                **placed.absent_from_bal,
            }
        ),
    )


SLOT_CALL_SUCCEEDED = 0x01
"""Storage slot a calling contract writes its call's result to."""


@pytest.mark.exception_test
@pytest.mark.with_all_protocol_verifiers
@pytest.mark.with_all_delegation_designations
@pytest.mark.parametrize("account", ["sender", "payer"])
@with_code_at_verifier
def test_verify_frame_account_delegated_to_protocol_verifier(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    protocol_verifier: Address,
    account: str,
    verifier_code: CodeAt,
) -> None:
    """
    Reject the transaction whose sender or payer designates a protocol
    verifier, although a proof frame proves that account's signature:
    its `VERIFY` frame follows the designation rather than running the
    default code, executes nothing, and so approves nothing, also when
    the verifier's address holds code that approves.
    """
    place_code_at(
        pre, protocol_verifier, verifier_code, code=approving_code(account)
    )
    approver = pre.fund_eoa(delegation=protocol_verifier)
    tx, post = verify_frame_approval(
        pre,
        fork,
        approver,
        account,
        error=TransactionException.TYPE_6_INVALID_FRAME_EXECUTION,
    )
    state_test(pre=pre, tx=tx, post=post)


def approving_code(account: str) -> Bytecode:
    """Return code that approves as `account` in its `VERIFY` frame."""
    if account == "sender":
        return APPROVE_ALL
    elif account == "payer":
        return Op.APPROVE(0, 0, Spec.APPROVE_PAYMENT)
    else:
        raise ValueError(account)


def verify_frame_approval(
    pre: Alloc,
    fork: Fork,
    approver: EOA,
    account: str,
    error: TransactionException | None,
    delegate: EOA | None = None,
) -> Tuple[Transaction, Dict[Address, Account]]:
    """
    Return a transaction that `approver` approves in its `VERIFY` frame
    as the sender or as the payer, after a proof frame proves its
    signature, and the post-state of both accounts.
    """
    approver_account = pre[approver]
    assert approver_account is not None
    approver_code = approver_account.code

    proofs = [Frame.proof(approver)]
    if delegate is not None:
        # A default code that checked the delegate's key instead of the
        # approver's would then approve, failing the fill.
        proofs.append(Frame.proof(delegate))

    if account == "sender":
        sender = approver
        frames = [*proofs, Frame.verify()]
    elif account == "payer":
        sender = pre.fund_eoa()
        frames = [
            Frame.proof(sender),
            *proofs,
            Frame.verify(flags=Spec.APPROVE_EXECUTION),
            Frame.verify(flags=Spec.APPROVE_PAYMENT, target=approver),
        ]
    else:
        raise ValueError(account)

    tx = Transaction(
        sender=sender,
        frames=frames,
        max_priority_fee_per_gas=0,
        error=error,
    )
    if error is None:
        tx = tx.resolve_frames(fork, payer=approver)
        nonce_change = 1
        # Without a tip, the approver pays the base fee on its gas.
        fee = tx.frame_settlement(fork).payer_gas_used() * BASE_FEE
    else:
        # The rejected transaction leaves every account untouched.
        nonce_change = 0
        fee = 0

    post: Dict[Address, Account]
    if account == "sender":
        post = {
            sender: Account(
                code=approver_code,
                nonce_change=nonce_change,
                balance_change=-fee,
            )
        }
    elif account == "payer":
        post = {
            sender: Account(nonce_change=nonce_change, balance_change=0),
            approver: Account(
                code=approver_code, nonce_change=0, balance_change=-fee
            ),
        }
    else:
        raise ValueError(account)

    return tx, post


@pytest.mark.with_all_delegation_designations
@pytest.mark.parametrize(
    "delegate",
    [
        pytest.param(
            "key_only_account",
            marks=pytest.mark.exception_test,
            id="key_only_account",
        ),
        pytest.param(
            "no_account", marks=pytest.mark.exception_test, id="no_account"
        ),
        pytest.param(
            "default_account",
            marks=pytest.mark.exception_test,
            id="default_account",
        ),
        pytest.param("not_delegated", id="not_delegated"),
    ],
)
@pytest.mark.parametrize("account", ["sender", "payer"])
def test_verify_frame_account_delegated_to_codeless_target(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    delegate: str,
    account: str,
) -> None:
    """
    Reject the transaction whose sender or payer designates an address
    without code, although a proof frame proves that account's
    signature: its `VERIFY` frame follows the designation into empty
    code rather than running the default code, and so approves nothing.
    An EIP-7702 designation of `DEFAULT_ACCOUNT` is no exception. An
    account without code gets the default code, which approves.
    """
    delegate_eoa: EOA | None = None
    delegation: Address | None
    designation: DelegationDesignation | None = None
    if delegate == "key_only_account":
        delegate_eoa = pre.fund_eoa()
        delegation = delegate_eoa
    elif delegate == "no_account":
        delegate_eoa = pre.fund_eoa(amount=0)
        delegation = delegate_eoa
    elif delegate == "default_account":
        delegation = DEFAULT_ACCOUNT
        # Pin the EIP-7702 designation: the ECDSA-disabled one of EIP-7851
        # would run the default code.
        designation = DelegationDesignation.ECDSA_ENABLED
    elif delegate == "not_delegated":
        delegation = None
    else:
        raise ValueError(delegate)

    if delegation is None:
        approver = pre.fund_eoa()
        error = None
    else:
        approver = pre.fund_eoa(
            delegation=delegation, delegation_designation=designation
        )
        error = TransactionException.TYPE_6_INVALID_FRAME_EXECUTION

    tx, post = verify_frame_approval(
        pre, fork, approver, account, error, delegate=delegate_eoa
    )
    state_test(
        env=Environment(base_fee_per_gas=BASE_FEE), pre=pre, tx=tx, post=post
    )


@pytest.mark.exception_test
@pytest.mark.with_all_precompiles
@pytest.mark.with_all_delegation_designations
@pytest.mark.parametrize("account", ["sender", "payer"])
@with_code_at_precompile
def test_verify_frame_account_delegated_to_precompile(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    precompile: int,
    account: str,
    precompile_code: CodeAt,
) -> None:
    """
    Reject the transaction whose sender or payer designates a
    precompile, although a proof frame proves that account's signature:
    its `VERIFY` frame runs the precompile's empty code, as any
    delegated call does, rather than the default code, also when the
    precompile's address holds code that approves.
    """
    place_code_at(
        pre, Address(precompile), precompile_code, code=approving_code(account)
    )
    approver = pre.fund_eoa(delegation=Address(precompile))
    tx, post = verify_frame_approval(
        pre,
        fork,
        approver,
        account,
        error=TransactionException.TYPE_6_INVALID_FRAME_EXECUTION,
    )
    state_test(pre=pre, tx=tx, post=post)


def protocol_verifier_neighbour(fork: Fork, above: bool) -> Address:
    """
    Return the address next to the fork's protocol verifiers, below the
    lowest or above the highest of them, which is an ordinary account.
    """
    verifiers = sorted(
        int.from_bytes(verifier, "big")
        for verifier in fork.protocol_verifiers()
    )
    neighbour = Address(verifiers[-1] + 1 if above else verifiers[0] - 1)
    assert neighbour not in fork.protocol_verifiers()
    assert neighbour not in fork.precompiles()
    return neighbour


@pytest.mark.parametrize(
    "above",
    [
        pytest.param(False, id="below_the_protocol_verifiers"),
        pytest.param(True, id="above_the_protocol_verifiers"),
    ],
)
@pytest.mark.parametrize("reached_by", ["frame_target", "call"])
def test_protocol_verifier_neighbour(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    above: bool,
    reached_by: str,
) -> None:
    """
    Treat the codeless address next to the protocol verifiers as an
    ordinary account, where a frame targeting it and a `CALL` to it both
    succeed: the exact set of protocol verifiers halts a message call,
    not an address range around it.
    """
    sender = pre.fund_eoa()
    neighbour = protocol_verifier_neighbour(fork, above)
    accepted_input = Frame.proof(sender, msg=DIGEST).data

    frame: Frame
    post: Dict[Address, Optional[Account]] = {sender: Account(nonce=1)}
    if reached_by == "frame_target":
        frame = Frame.default(
            target=neighbour, data=accepted_input, gas_limit_delta=0
        )
    elif reached_by == "call":
        caller_code = Op.SSTORE(
            SLOT_CALL_SUCCEEDED,
            Op.CALL(gas=0, address=neighbour, address_warm=False),
        )
        caller = pre.deploy_contract(code=caller_code)
        frame = Frame.sender(target=caller, code=caller_code)
        post[caller] = Account(storage={SLOT_CALL_SUCCEEDED: 1})
    else:
        raise ValueError(f"unknown access: {reached_by}")

    tx = Transaction(
        sender=sender, frames=[Frame.verify(), frame]
    ).resolve_frames(fork)

    state_test(pre=pre, tx=tx, post=post)


@pytest.mark.exception_test
@pytest.mark.parametrize(
    "above",
    [
        pytest.param(False, id="below_the_protocol_verifiers"),
        pytest.param(True, id="above_the_protocol_verifiers"),
    ],
)
def test_proof_frame_verifier_next_to_the_protocol_verifiers(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    above: bool,
) -> None:
    """
    Reject the transaction whose proof frame names the codeless address
    next to the protocol verifiers as its verifier, with a proof the
    secp256k1 verifier accepts: no verifier is evaluated at an address
    outside the exact set, and a verifier without code proves nothing.
    """
    sender = pre.fund_eoa()

    tx = Transaction(
        sender=sender,
        frames=[
            Frame.proof(sender),
            Frame.proof(
                sender,
                msg=DIGEST,
                target=protocol_verifier_neighbour(fork, above),
            ),
            Frame.verify(),
        ],
        error=TransactionException.TYPE_6_INVALID_FRAME_EXECUTION,
    )

    # The rejected transaction leaves the sender's nonce untouched.
    state_test(pre=pre, tx=tx, post={sender: Account(nonce=0)})
