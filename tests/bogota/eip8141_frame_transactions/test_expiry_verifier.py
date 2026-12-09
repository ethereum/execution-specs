"""
Tests for the expiry verifier frames of
[EIP-8141: Frame Transaction](https://eips.ethereum.org/EIPS/eip-8141).

A `VERIFY` frame targeting the expiry verifier predeploy carries an
unsigned big-endian expiry timestamp in its data. The predeploy's code
returns successfully while the block timestamp is at or before that
expiry, and reverts once the block timestamp exceeds it — invalidating
the whole transaction.
"""

import pytest
from execution_testing import (
    Account,
    Alloc,
    Bytes,
    Environment,
    Fork,
    Frame,
    Op,
    StateTestFiller,
    Transaction,
    TransactionException,
)

from .helpers import (
    expiry_verifier_gas,
)
from .spec import Spec, ref_spec_8141

REFERENCE_SPEC_GIT_PATH = ref_spec_8141.git_path
REFERENCE_SPEC_VERSION = ref_spec_8141.version

pytestmark = pytest.mark.valid_from("Bogota")

SLOT_EXECUTED = 0x01
"""Storage slot used by target contracts to record execution."""

BLOCK_TIMESTAMP = 1_000
"""Timestamp of the block executing the frame transaction."""


@pytest.mark.parametrize(
    "expiry,error",
    [
        pytest.param(BLOCK_TIMESTAMP + 1, None, id="future_expiry"),
        pytest.param(BLOCK_TIMESTAMP, None, id="expiry_at_block_timestamp"),
        pytest.param(
            BLOCK_TIMESTAMP - 1,
            TransactionException.TYPE_6_INVALID_FRAME_EXECUTION,
            id="expired",
            marks=pytest.mark.exception_test,
        ),
    ],
)
def test_expiry_verifier_frame(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    expiry: int,
    error: TransactionException | None,
) -> None:
    """
    Execute a frame transaction carrying an expiry verifier frame.

    While the block timestamp is at or before the expiry — including
    exactly at it — the frame succeeds and the transaction executes.
    Once the block timestamp exceeds the expiry, the predeploy
    reverts, which for a `VERIFY` frame invalidates the whole
    transaction.
    """
    sender = pre.fund_eoa()
    target_code = Op.SSTORE(SLOT_EXECUTED, 1) + Op.STOP
    target = pre.deploy_contract(code=target_code)

    tx = Transaction(
        sender=sender,
        frames=[
            Frame.verify(),
            Frame.expiry(
                data=Bytes(expiry.to_bytes(Spec.EXPIRY_DATA_LENGTH, "big")),
                execution_gas=expiry_verifier_gas(fork),
            ),
            Frame.sender(target=target, code=target_code),
        ],
        error=error,
    ).resolve_frames(fork)

    state_test(
        env=Environment(timestamp=BLOCK_TIMESTAMP),
        pre=pre,
        tx=tx,
        post={
            target: Account(
                storage={SLOT_EXECUTED: 0 if error else 1},
            ),
        },
    )


@pytest.mark.exception_test
def test_expiry_verifier_as_proof_verifier(
    state_test: StateTestFiller,
    pre: Alloc,
) -> None:
    """
    Reject the transaction whose proof frame names the expiry verifier
    as its verifier, with an expiry that has not passed as the proof.

    The verifier's code accepts its expiry only as the whole of its
    input, and a proof frame's input starts with the claim, so the
    proof frame fails.
    """
    sender = pre.fund_eoa()
    expiry = BLOCK_TIMESTAMP + 1

    tx = Transaction(
        sender=sender,
        frames=[
            Frame.proof(sender),
            Frame.proof(
                key=sender,
                proof=Bytes(expiry.to_bytes(Spec.EXPIRY_DATA_LENGTH, "big")),
                target=Spec.EXPIRY_VERIFIER,
            ),
            Frame.verify(),
        ],
        error=TransactionException.TYPE_6_INVALID_FRAME_EXECUTION,
    )

    # The rejected transaction leaves the sender's nonce untouched.
    state_test(
        env=Environment(timestamp=BLOCK_TIMESTAMP),
        pre=pre,
        tx=tx,
        post={sender: Account(nonce=0)},
    )
