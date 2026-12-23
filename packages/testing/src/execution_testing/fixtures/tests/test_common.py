"""Tests for the common fixture types."""

import json
from pathlib import Path
from typing import Any, Dict, List

import ethereum_rlp as eth_rlp
import pytest
from ethereum.crypto.hash import Hash32
from ethereum.forks.bogota.blocks import (
    FrameReceipt,
    FrameTransactionReceipt,
    GasUsed,
    Log,
    decode_receipt,
    frame_transaction_receipt_root,
)
from ethereum.forks.bogota.transactions.frame_transaction import FrameStatus
from ethereum.state import Address
from ethereum_types.numeric import Uint

from execution_testing.base_types import Bloom, Bytes, Hash
from execution_testing.test_types.receipt_types import TransactionReceipt
from execution_testing.test_types.transaction_types import Transaction

from ..common import FixtureTransactionReceipt

LOG = {
    "address": "0x" + "11" * 20,
    "topics": ["0x" + "22" * 32],
    "data": "0x3344",
}


@pytest.mark.parametrize(
    "logs,expected_log_count",
    [
        pytest.param(None, 0, id="null_logs"),
        pytest.param([], 0, id="empty_logs"),
        pytest.param([LOG], 1, id="one_log"),
    ],
)
def test_receipt_from_t8n_logs(
    logs: List[Dict[str, Any]] | None, expected_log_count: int
) -> None:
    """Build a fixture receipt from t8n output with null, empty or set logs."""
    receipt = TransactionReceipt.model_validate(
        {
            "status": "0x1",
            "cumulativeGasUsed": "0x5208",
            "logsBloom": Bloom(0),
            "logs": logs,
        }
    )
    fixture_receipt = FixtureTransactionReceipt.from_transaction_receipt(
        receipt, Transaction(gas_limit=21_000).with_signature_and_sender()
    )
    assert len(fixture_receipt.logs) == expected_log_count


EIP_RECEIPT_VECTORS = json.loads(
    (
        Path(__file__).resolve().parents[6]
        / "tests"
        / "bogota"
        / "eip8141_frame_transactions"
        / "receipt_vectors.json"
    ).read_text()
)
"""
The EIP's frame transaction receipts, a copy of its
`assets/eip-8141/receipt-vectors.json`.
"""


def spec_receipt(fields: Dict[str, Any]) -> FrameTransactionReceipt:
    """Return the receipt `fields` describe as the spec's type."""
    return FrameTransactionReceipt(
        cumulative_gas_used=Uint(int(fields["cumulativeGasUsed"], 16)),
        payer=Address(Bytes(fields["payer"])),
        frame_receipts=tuple(
            FrameReceipt(
                status=FrameStatus(Uint(int(frame["status"], 16))),
                gas_used=GasUsed(
                    execution=Uint(int(frame["gasUsed"]["execution"], 16)),
                    state=Uint(int(frame["gasUsed"]["state"], 16)),
                ),
                logs=tuple(
                    Log(
                        address=Address(Bytes(log["address"])),
                        topics=tuple(
                            Hash32(Bytes(topic)) for topic in log["topics"]
                        ),
                        data=Bytes(log["data"]),
                    )
                    for log in frame["logs"]
                ),
            )
            for frame in fields["frameReceipts"]
        ),
    )


def fixture_receipt(fields: Dict[str, Any]) -> FixtureTransactionReceipt:
    """Return the receipt `fields` describe as a fixture holds it."""
    return FixtureTransactionReceipt.model_validate(
        {
            "type": "0x6",
            "transactionHash": Hash(0),
            "cumulativeGasUsed": fields["cumulativeGasUsed"],
            "bloom": Bloom(0),
            "logs": [],
            "payer": fields["payer"],
            "frameReceipts": [
                {
                    "status": frame["status"],
                    "gasUsed": frame["gasUsed"]["execution"],
                    "stateGasUsed": frame["gasUsed"]["state"],
                    "logs": frame["logs"],
                }
                for frame in fields["frameReceipts"]
            ],
        }
    )


@pytest.mark.parametrize(
    "vector", EIP_RECEIPT_VECTORS, ids=lambda vector: vector["name"]
)
def test_frame_receipt_root_eip_vectors(vector: Dict[str, Any]) -> None:
    """
    The spec and the framework give each of the EIP's receipts the root
    that the EIP lists for it, which the receipts trie holds.
    """
    expected = Bytes(vector["receiptRoot"])
    assert frame_transaction_receipt_root(spec_receipt(vector)) == expected
    assert fixture_receipt(vector).trie_value() == b"\x06" + expected


def distinct_bytes(start: int, length: int) -> Bytes:
    """Return `length` bytes counting up from `start`."""
    return Bytes(bytes(range(start, start + length)))


def frame_fields(
    status: FrameStatus, execution: int, state: int, *logs: Dict[str, Any]
) -> Dict[str, Any]:
    """Return the fields of one frame's receipt."""
    return {
        "status": hex(int(status)),
        "gasUsed": {"execution": hex(execution), "state": hex(state)},
        "logs": list(logs),
    }


MAX_UINT64 = 2**64 - 1

DISTINCT_RECEIPT: Dict[str, Any] = {
    "payer": distinct_bytes(1, 20),
    "cumulativeGasUsed": hex(MAX_UINT64),
    "frameReceipts": [
        frame_fields(
            FrameStatus.SUCCESS,
            MAX_UINT64,
            MAX_UINT64 - 1,
            {
                "address": distinct_bytes(21, 20),
                # As many topics as a log can hold.
                "topics": [Hash(topic) for topic in (3, 4, 5, 6)],
                # Spans several chunks and ends in a zero byte.
                "data": Bytes(distinct_bytes(1, 69) + b"\x00"),
            },
            {
                "address": distinct_bytes(41, 20),
                "topics": [],
                "data": Bytes(b"\x02\x03\x04"),
            },
        ),
        frame_fields(FrameStatus.SKIPPED, 0, 0),
        frame_fields(
            FrameStatus.FAILURE,
            9,
            2**35,
            {
                "address": distinct_bytes(61, 20),
                "topics": [Hash(7)],
                "data": Bytes(b""),
            },
        ),
        frame_fields(FrameStatus.SUCCESS, 1, 0),
        frame_fields(FrameStatus.FAILURE, 2**33 + 1, 5),
        frame_fields(
            FrameStatus.SUCCESS,
            7,
            2**40,
            {
                "address": distinct_bytes(81, 20),
                "topics": [],
                "data": Bytes(b"\x00"),
            },
        ),
    ],
}
"""
A receipt whose logs and addresses all differ, so a field read in the
wrong order or at the wrong width changes its encoding and its root.
"""


@pytest.mark.parametrize(
    "fields",
    [
        *(
            pytest.param(vector, id=vector["name"])
            for vector in EIP_RECEIPT_VECTORS
        ),
        pytest.param(DISTINCT_RECEIPT, id="distinct_logs"),
    ],
)
def test_frame_receipt_matches_the_spec(fields: Dict[str, Any]) -> None:
    """
    The framework encodes and hashes a frame receipt as the spec does,
    and the spec decodes that encoding back to the same receipt.
    """
    spec, fixture = spec_receipt(fields), fixture_receipt(fields)
    encoded = fixture.rlp()
    assert encoded == b"\x06" + eth_rlp.encode(spec)
    assert decode_receipt(encoded) == spec
    assert fixture.trie_value() == (
        b"\x06" + frame_transaction_receipt_root(spec)
    )
