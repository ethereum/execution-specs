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
    Alloc,
    Bytecode,
    Conditional,
    Fork,
    Frame,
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
    recover,
    signed_input,
)
from .spec import ref_spec_8151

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
    "owner_has_code",
    [
        pytest.param(False, id="balance-only"),
        pytest.param(
            True,
            id="contract",
            marks=[pytest.mark.pre_alloc_mutable, pytest.mark.exception_test],
        ),
    ],
)
def test_verify_frame_recovers_owner(
    state_test: StateTestFiller,
    pre: Alloc,
    owner_has_code: bool,
) -> None:
    """
    Test that a contract sender whose `VERIFY` frame approves only when
    ecrecover returns its owner invalidates the transaction once the
    owner has code that is not a delegation designation.
    """
    owner = fund_signer(pre, has_code=owner_has_code)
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
