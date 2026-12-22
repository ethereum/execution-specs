"""
Tests for ecrecover inside the frames of an
[EIP-8141](https://eips.ethereum.org/EIPS/eip-8141) frame transaction under
[EIP-8151: Account Code Restricted ecRecover](https://eips.ethereum.org/EIPS/eip-8151).

The secp256k1 protocol verifier evaluates a proof frame without looking at
the signer's code, while ecrecover in a frame withholds a signer whose code
is not a delegation designation. The sender starts the transaction warm,
and a proof frame leaves its signer cold.
"""

import pytest
from execution_testing import (
    Account,
    Address,
    Alloc,
    Bytecode,
    CodeGasMeasure,
    Conditional,
    Fork,
    Frame,
    FrameFlag,
    FrameOutcome,
    Op,
    StateTestFiller,
    Storage,
    Transaction,
    TransactionException,
)

from ..eip8141_frame_transactions.spec import Spec as Spec8141
from .helpers import (
    INPUT_SIZE,
    LEGACY_FIXED_GAS,
    OUTPUT_OFFSET,
    SENTINEL,
    fund_signer,
    fund_signer_as,
    recover,
    recoverable_for_any_v,
    recovered_ignoring_v,
    signed_input,
)
from .spec import Spec, ref_spec_8151

REFERENCE_SPEC_GIT_PATH = ref_spec_8151.git_path
REFERENCE_SPEC_VERSION = ref_spec_8151.version

pytestmark = pytest.mark.valid_from("EIP8151")

APPROVE_ALL = Op.APPROVE(0, 0, Spec8141.APPROVE_EXECUTION_AND_PAYMENT)
"""Code of a sender that approves the transaction unconditionally."""


@pytest.mark.parametrize(
    "sender_has_code",
    [
        pytest.param(False, id="empty-code"),
        pytest.param(True, id="contract", marks=pytest.mark.pre_alloc_mutable),
    ],
)
def test_proof_frame_ignores_signer_code(
    state_test: StateTestFiller,
    pre: Alloc,
    sender_has_code: bool,
) -> None:
    """
    Test that the protocol accepts the sender's secp256k1 proof frame
    whatever the sender's code, while ecrecover of the same key in a later
    frame withholds a sender whose code is not a delegation designation.
    """
    sender = pre.fund_eoa(code=APPROVE_ALL if sender_has_code else None)

    # Empty output leaves the sentinel in the output word.
    storage = Storage()
    probe = pre.deploy_contract(
        Op.CALLDATACOPY(0, 0, INPUT_SIZE)
        + Op.MSTORE(OUTPUT_OFFSET, SENTINEL)
        + Op.SSTORE(storage.store_next(1, "success"), recover())
        + Op.SSTORE(
            storage.store_next(
                SENTINEL if sender_has_code else int.from_bytes(sender),
                "output",
            ),
            Op.MLOAD(OUTPUT_OFFSET),
        ),
        storage=storage.canary(),
    )

    tx = Transaction(
        sender=sender,
        frames=[
            Frame.proof(sender),
            Frame.verify(),
            Frame.default(target=probe, data=signed_input(sender)),
        ],
    )

    # The probe's storage shows the transaction was included.
    state_test(pre=pre, post={probe: Account(storage=storage)}, tx=tx)


@pytest.mark.parametrize(
    "gas_delta,call_succeeds",
    [
        pytest.param(0, True, id="exact"),
        pytest.param(-1, False, id="minus-one"),
    ],
)
@pytest.mark.parametrize(
    "signer_is_sender",
    [
        pytest.param(True, id="sender"),
        pytest.param(False, id="proof-frame-signer"),
    ],
)
def test_frame_signer_warmth(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    signer_is_sender: bool,
    gas_delta: int,
    call_succeeds: bool,
) -> None:
    """
    Test that ecrecover in a frame prices the transaction sender's code
    check warm, and a second proof frame's signer cold, even though the
    protocol recovered that signer while evaluating the proof frame.
    """
    sender = pre.fund_eoa()
    proof_signer = pre.fund_eoa()
    signer = sender if signer_is_sender else proof_signer

    storage = Storage()
    probe = pre.deploy_contract(
        Op.CALLDATACOPY(0, 0, INPUT_SIZE)
        + Op.SSTORE(
            storage.store_next(int(call_succeeds), "success"),
            recover(
                gas=fork.ecrecover_gas(
                    recovered=True, address_warm=signer_is_sender
                )
                + gas_delta
            ),
        ),
        storage=storage.canary(),
    )

    # The probe runs before any frame enters the sender, so only the
    # transaction's initial warm set prices the code check.
    tx = Transaction(
        sender=sender,
        frames=[
            Frame.proof(sender),
            Frame.proof(proof_signer),
            Frame.default(target=probe, data=signed_input(signer)),
            Frame.verify(),
        ],
    )

    state_test(pre=pre, post={probe: Account(storage=storage)}, tx=tx)


@pytest.mark.parametrize(
    "owner_code",
    [
        pytest.param("balance-only", id="balance-only"),
        pytest.param("delegated", id="delegated"),
        pytest.param(
            "contract",
            id="contract",
            marks=[pytest.mark.pre_alloc_mutable, pytest.mark.exception_test],
        ),
    ],
)
def test_verify_frame_recovers_owner(
    state_test: StateTestFiller,
    pre: Alloc,
    owner_code: str,
) -> None:
    """
    Test that a contract sender whose `VERIFY` frame approves only when
    ecrecover returns its owner invalidates the transaction once the
    owner has code that is not a delegation designation.
    """
    owner = fund_signer_as(pre, owner_code)
    owner_has_code = owner_code == "contract"
    sender = pre.deploy_contract(
        Op.CALLDATACOPY(0, 0, INPUT_SIZE)
        + Op.POP(recover())
        + Conditional(
            condition=Op.EQ(Op.MLOAD(OUTPUT_OFFSET), owner),
            if_true=APPROVE_ALL,
            if_false=Op.REVERT(0, 0),
        ),
        balance=10**18,
    )

    tx = Transaction(
        sender=sender,
        nonce=1,
        frames=[Frame.verify(data=signed_input(owner))],
        error=(
            TransactionException.TYPE_6_INVALID_FRAME_EXECUTION
            if owner_has_code
            else None
        ),
    )

    state_test(
        pre=pre,
        post={sender: Account(nonce=1 if owner_has_code else 2)},
        tx=tx,
    )


@pytest.mark.parametrize(
    "helper_exit,call_succeeds",
    [
        pytest.param(None, False, id="no-helper"),
        pytest.param(Op.STOP, True, id="helper"),
        # A failed frame leaves the warm set as it found it.
        pytest.param(Op.REVERT(0, 0), False, id="reverted-helper"),
        pytest.param(Op.INVALID, False, id="halted-helper"),
    ],
)
def test_helper_frame_warms_signer(
    state_test: StateTestFiller,
    pre: Alloc,
    helper_exit: Bytecode | None,
    call_succeeds: bool,
) -> None:
    """
    Test that a frame which reads a signer's balance leaves it warm for a
    later frame, where a caller forwarding the flat fee ecrecover charged
    before the restriction then recovers it, and runs out of gas without.
    """
    sender = pre.fund_eoa()
    signer = pre.fund_eoa()

    storage = Storage()
    probe = pre.deploy_contract(
        Op.CALLDATACOPY(0, 0, INPUT_SIZE)
        + Op.MSTORE(OUTPUT_OFFSET, SENTINEL)
        + Op.SSTORE(
            storage.store_next(int(call_succeeds), "success"),
            recover(gas=LEGACY_FIXED_GAS),
        )
        + Op.SSTORE(
            storage.store_next(
                signer if call_succeeds else SENTINEL, "output"
            ),
            Op.MLOAD(OUTPUT_OFFSET),
        ),
        storage=storage.canary(),
    )

    # A frame transaction has no access list, so only a frame can warm
    # the signer.
    helper_frames = []
    if helper_exit is not None:
        helper = pre.deploy_contract(Op.POP(Op.BALANCE(signer)) + helper_exit)
        helper_frames.append(Frame.default(target=helper))

    tx = Transaction(
        sender=sender,
        frames=[
            Frame.proof(sender),
            *helper_frames,
            Frame.default(target=probe, data=signed_input(signer)),
            Frame.verify(),
        ],
    )

    state_test(pre=pre, post={probe: Account(storage=storage)}, tx=tx)


@pytest.mark.parametrize(
    "warming_frame",
    [
        pytest.param(False, id="cold-owner", marks=pytest.mark.exception_test),
        pytest.param(True, id="warming-verify-frame"),
    ],
)
def test_verify_frame_fixed_gas(
    state_test: StateTestFiller,
    pre: Alloc,
    warming_frame: bool,
) -> None:
    """
    Test that a contract sender whose `VERIFY` frame forwards the flat fee
    ecrecover charged before the restriction invalidates the transaction
    while its owner is cold, and approves once an earlier `VERIFY` frame
    has read the owner's balance.
    """
    owner = pre.fund_eoa()
    sender = pre.deploy_contract(
        Op.CALLDATACOPY(0, 0, INPUT_SIZE)
        + Op.POP(recover(gas=LEGACY_FIXED_GAS))
        + Conditional(
            condition=Op.EQ(Op.MLOAD(OUTPUT_OFFSET), owner),
            if_true=APPROVE_ALL,
            if_false=Op.REVERT(0, 0),
        ),
        balance=10**18,
    )

    # The warming frame only reads the owner and approves nothing.
    warming_frames = []
    if warming_frame:
        warmer = pre.deploy_contract(Op.POP(Op.BALANCE(owner)) + Op.STOP)
        warming_frames.append(
            Frame.verify(flags=Spec8141.APPROVE_NONE, target=warmer)
        )

    tx = Transaction(
        sender=sender,
        nonce=1,
        frames=[*warming_frames, Frame.verify(data=signed_input(owner))],
        error=(
            None
            if warming_frame
            else TransactionException.TYPE_6_INVALID_FRAME_EXECUTION
        ),
    )

    # Only an approved transaction increments the sender's nonce.
    state_test(
        pre=pre,
        post={sender: Account(nonce=2 if warming_frame else 1)},
        tx=tx,
    )


@pytest.mark.parametrize(
    "budget_delta,outcome",
    [
        pytest.param(1, FrameOutcome.SUCCESS, id="one-spare"),
        pytest.param(0, FrameOutcome.SUCCESS, id="exact"),
        pytest.param(-1, FrameOutcome.HALT, id="minus-one"),
        # Batched with a frame that reverts, which undoes the batch.
        pytest.param(0, FrameOutcome.UNROLLED, id="unrolled-batch"),
    ],
)
@pytest.mark.parametrize(
    "signer_kind",
    [
        pytest.param("balance-only", id="balance-only"),
        pytest.param(
            "contract", id="contract", marks=pytest.mark.pre_alloc_mutable
        ),
        pytest.param("sender", id="sender"),
        pytest.param("invalid-v", id="invalid-v"),
    ],
)
def test_frame_targeting_ecrecover(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    signer_kind: str,
    budget_delta: int,
    outcome: FrameOutcome,
) -> None:
    """
    Test that a frame whose target is ecrecover is charged the code check
    of the recovered signer, and leaves the signer warm for later frames
    only when the frame pays for it and is not undone.
    """
    sender = pre.fund_eoa()
    signer: Address
    if signer_kind == "balance-only":
        signer, signer_warm = pre.fund_eoa(), False
        data = signed_input(signer)
    elif signer_kind == "contract":
        signer, signer_warm = fund_signer(pre, has_code=True), False
        data = signed_input(signer)
    elif signer_kind == "sender":
        signer, signer_warm = sender, True
        data = signed_input(signer)
    elif signer_kind == "invalid-v":
        # A `v` other than 27 or 28 fails before any recovery, even for an
        # input that another recovery id would recover to the signer.
        data = recoverable_for_any_v(29)
        signer, signer_warm = recovered_ignoring_v(data), False
    else:
        raise ValueError(f"unknown signer: {signer_kind}")
    recovered = signer_kind != "invalid-v"
    batched = outcome == FrameOutcome.UNROLLED

    # A failed recovery never reads the signer, and a frame that halts or
    # is unrolled drops what it warmed.
    warm_after = signer_warm or (recovered and outcome == FrameOutcome.SUCCESS)
    balance = Op.BALANCE(address=signer, address_warm=warm_after)
    access_gas = Op.BALANCE(address_warm=warm_after).gas_cost(fork)
    storage = Storage()
    probe_code = CodeGasMeasure(
        code=balance,
        overhead_cost=balance.gas_cost(fork) - access_gas,
        extra_stack_items=1,
        sstore_key=storage.store_next(access_gas, "balance_gas"),
    )
    probe = pre.deploy_contract(probe_code)

    frames = [
        Frame.verify(),
        # The receipt pins what the frame spent, so a spare budget shows
        # the remainder is not charged.
        Frame.default(
            target=Spec.ECRECOVER,
            data=data,
            flags=FrameFlag.ATOMIC_BATCH if batched else FrameFlag(0),
            execution_gas=fork.ecrecover_gas(
                recovered=recovered, address_warm=signer_warm
            ),
            gas_limit_delta=budget_delta,
            outcome=outcome,
        ),
    ]
    if batched:
        reverter_code = Op.REVERT(0, 0)
        frames.append(
            Frame.default(
                target=pre.deploy_contract(reverter_code),
                code=reverter_code,
                outcome=FrameOutcome.REVERT,
            )
        )
    frames.append(Frame.default(target=probe, code=probe_code))

    tx = Transaction(sender=sender, frames=frames).resolve_frames(fork)

    state_test(pre=pre, post={probe: Account(storage=storage)}, tx=tx)
