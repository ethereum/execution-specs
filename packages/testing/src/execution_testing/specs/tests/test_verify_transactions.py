"""Tests for `verify_transactions`."""

import pytest

from execution_testing.base_types import Bloom, Hash
from execution_testing.client_clis.cli_types import Result
from execution_testing.forks import Bogota
from execution_testing.test_types import (
    EOA,
    Frame,
    FrameReceipt,
    Transaction,
    TransactionReceipt,
    TransactionReceiptMismatchError,
)

from ..helpers import verify_transactions


def result_reporting(*receipts: TransactionReceipt) -> Result:
    """Return a transition tool result that reports `receipts`."""
    return Result(
        state_root=Hash(0),
        transactions_trie=Hash(0),
        receipts_root=Hash(0),
        logs_hash=Hash(0),
        logs_bloom=Bloom(0),
        receipts=list(receipts),
        gas_used=0,
    )


def test_written_frame_receipts_follow_the_added_proof_receipt() -> None:
    """
    A frame transaction that added the sender's proof frame is verified
    against that frame's receipt followed by the frame receipts the
    test wrote.
    """
    written = FrameReceipt(status=1, gas_used=7)
    tx = Transaction(
        sender=EOA(key=1),
        frames=[Frame.verify()],
        expected_receipt=TransactionReceipt(frame_receipts=[written]),
    )
    assert tx.frames is not None
    proof_receipt = tx.frames[0].receipt(Bogota)

    rejected = verify_transactions(
        txs=[tx],
        result=result_reporting(
            TransactionReceipt(frame_receipts=[proof_receipt, written])
        ),
        transition_tool_exceptions_reliable=True,
    )
    assert rejected == []

    # A proof frame that does not hold is a mismatch, so the pass above
    # is not one of a verification that was skipped.
    failed_proof_receipt = proof_receipt.model_copy(update={"status": 0})
    with pytest.raises(
        TransactionReceiptMismatchError,
        match=r"frame_receipts\[0\]\.status",
    ):
        verify_transactions(
            txs=[tx],
            result=result_reporting(
                TransactionReceipt(
                    frame_receipts=[failed_proof_receipt, written]
                )
            ),
            transition_tool_exceptions_reliable=True,
        )
