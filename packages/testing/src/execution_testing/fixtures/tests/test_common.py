"""Tests for the common fixture types."""

from typing import Any, Dict, List, NamedTuple

import pytest
from ethereum.forks.bogota.blocks import (
    BasicFrameReceipt,
    FrameTransactionReceiptOptions,
    GasUsed,
    decode_receipt,
    frame_receipt_trie_value,
)
from ethereum.forks.bogota.blocks import (
    FrameTransactionReceipt as SpecFrameTransactionReceipt,
)
from ethereum.forks.bogota.blocks import Log as SpecLog
from ethereum.forks.bogota.transactions.frame_transaction import FrameStatus
from ethereum.utils.ssz import encode
from ethereum_types.bytes import Bytes20, Bytes32
from ethereum_types.numeric import Uint

from execution_testing.base_types import Address, Bloom, Bytes, Hash
from execution_testing.test_types.receipt_types import TransactionReceipt
from execution_testing.test_types.transaction_types import (
    Transaction,
    TransactionType,
)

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


class ExampleLog(NamedTuple):
    """A log in an example frame receipt."""

    address: Address
    topics: List[Hash]
    data: Bytes


class ExampleFrame(NamedTuple):
    """One frame's entry in an example frame receipt."""

    status: FrameStatus
    execution_gas: int
    state_gas: int
    logs: List[ExampleLog]


class ExampleReceipt(NamedTuple):
    """
    An example frame transaction receipt, built as both the fixture's
    receipt and the spec's.
    """

    payer: Address
    cumulative_gas_used: int
    frames: List[ExampleFrame]

    def to_fixture(self) -> FixtureTransactionReceipt:
        """Return the receipt as the framework writes it into a fixture."""
        return FixtureTransactionReceipt.model_validate(
            {
                "transactionHash": Hash(0),
                "type": TransactionType.FRAME,
                "cumulativeGasUsed": self.cumulative_gas_used,
                "bloom": Bloom(0),
                "logs": [],
                "payer": self.payer,
                "frameReceipts": [
                    {
                        "status": int(frame.status),
                        "gasUsed": frame.execution_gas,
                        "stateGasUsed": frame.state_gas,
                        "logs": [log._asdict() for log in frame.logs],
                    }
                    for frame in self.frames
                ],
            }
        )

    def to_spec(self) -> SpecFrameTransactionReceipt:
        """Return the receipt as the spec's type."""
        return SpecFrameTransactionReceipt(
            cumulative_gas_used=Uint(self.cumulative_gas_used),
            payer=Bytes20(self.payer),
            frame_receipts=tuple(
                BasicFrameReceipt(
                    status=frame.status,
                    gas_used=GasUsed(
                        execution=Uint(frame.execution_gas),
                        state=Uint(frame.state_gas),
                    ),
                    logs=tuple(
                        SpecLog(
                            address=Bytes20(log.address),
                            topics=tuple(Bytes32(t) for t in log.topics),
                            data=bytes(log.data),
                        )
                        for log in frame.logs
                    ),
                )
                for frame in self.frames
            ),
        )


EIP_LOG = ExampleLog(
    Address(b"\x22" * 20), [Hash(1), Hash(2)], Bytes.fromhex("0080ff")
)
EIP_RECEIPT = ExampleReceipt(
    payer=Address(b"\x11" * 20),
    cumulative_gas_used=121_000,
    frames=[
        ExampleFrame(
            FrameStatus.SUCCESS, execution_gas=8_000, state_gas=0, logs=[]
        ),
        ExampleFrame(
            FrameStatus.SUCCESS,
            execution_gas=41_000,
            state_gas=32_000,
            logs=[EIP_LOG, EIP_LOG],
        ),
        ExampleFrame(
            FrameStatus.FAILURE, execution_gas=30_000, state_gas=0, logs=[]
        ),
        ExampleFrame(
            FrameStatus.SKIPPED, execution_gas=0, state_gas=0, logs=[]
        ),
    ],
)
"""
The receipt of `test_receipts` in the EIP's `assets/eip-8141/tests.py`,
at commit 7a7ed5049c of EIPs PR 12845.
"""

EIP_RECEIPT_ROOT = Hash(
    "0x3f3e7983830488e65ac01775115047df92b1d644a089de428c2235f4124ea779"
)
"""The root that same test gives `EIP_RECEIPT`."""

MAX_UINT64 = 2**64 - 1

DISTINCT_RECEIPT = ExampleReceipt(
    payer=Address(bytes(range(1, 21))),
    cumulative_gas_used=MAX_UINT64,
    frames=[
        ExampleFrame(
            FrameStatus.SUCCESS,
            execution_gas=MAX_UINT64,
            state_gas=MAX_UINT64 - 1,
            logs=[
                ExampleLog(
                    Address(bytes(range(21, 41))),
                    # MAX_TOPICS_PER_LOG in the EIP
                    [Hash(3), Hash(4), Hash(5), Hash(6)],
                    Bytes(bytes(range(1, 70)) + b"\x00"),
                ),
                ExampleLog(
                    Address(bytes(range(41, 61))), [], Bytes.fromhex("020304")
                ),
            ],
        ),
        ExampleFrame(
            FrameStatus.SKIPPED, execution_gas=0, state_gas=0, logs=[]
        ),
        ExampleFrame(
            FrameStatus.FAILURE,
            execution_gas=9,
            state_gas=2**35,
            logs=[
                ExampleLog(Address(bytes(range(61, 81))), [Hash(7)], Bytes())
            ],
        ),
        ExampleFrame(
            FrameStatus.SUCCESS, execution_gas=1, state_gas=0, logs=[]
        ),
        ExampleFrame(
            FrameStatus.FAILURE, execution_gas=2**33 + 1, state_gas=5, logs=[]
        ),
        ExampleFrame(
            FrameStatus.SUCCESS,
            execution_gas=7,
            state_gas=2**40,
            logs=[
                ExampleLog(Address(bytes(range(81, 101))), [], Bytes(b"\x00"))
            ],
        ),
    ],
)
"""
A receipt whose logs and addresses all differ, so a field read in the
wrong order or at the wrong width changes its encoding. It also fills a
log's topics, spans `data` over several chunks and reaches the largest
64-bit value.
"""


def test_frame_receipt_trie_value_matches_the_eip() -> None:
    """
    The EIP's example frame receipt enters the receipts trie as the frame
    transaction type and the root the EIP gives it, in the framework and
    in the spec.
    """
    expected = b"\x06" + bytes(EIP_RECEIPT_ROOT)  # the EIP's FRAME_TX_TYPE
    assert EIP_RECEIPT.to_fixture().trie_value() == expected
    assert frame_receipt_trie_value(EIP_RECEIPT.to_spec()) == expected


@pytest.mark.parametrize(
    "receipt",
    [
        pytest.param(EIP_RECEIPT, id="eip_example"),
        pytest.param(DISTINCT_RECEIPT, id="distinct_logs"),
    ],
)
def test_frame_receipt_matches_the_spec(receipt: ExampleReceipt) -> None:
    """
    The framework encodes and Merkleizes a frame receipt as the spec does,
    and the spec decodes that encoding back to the same receipt. The root
    hides each integer's width, which only the encoding shows.
    """
    spec_receipt = receipt.to_spec()
    fixture_receipt = receipt.to_fixture()
    encoded = fixture_receipt.rlp()
    assert encoded == b"\x06" + encode(
        spec_receipt, FrameTransactionReceiptOptions
    )
    assert decode_receipt(encoded) == spec_receipt
    assert fixture_receipt.trie_value() == frame_receipt_trie_value(
        spec_receipt
    )
