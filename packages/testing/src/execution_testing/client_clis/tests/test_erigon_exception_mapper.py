"""Test Erigon frame transaction error mappings."""

import pytest

from execution_testing.client_clis.clis.erigon import ErigonExceptionMapper
from execution_testing.exceptions import TransactionException


@pytest.mark.parametrize(
    "message",
    [
        "fee cap less than block base fee",
        "frame fee budget below base fees",
    ],
)
def test_insufficient_fee(message: str) -> None:
    """Map ordinary fee caps and total frame budgets to the same category."""
    assert ErigonExceptionMapper().message_to_exception(message) == [
        TransactionException.INSUFFICIENT_MAX_FEE_PER_GAS
    ]


@pytest.mark.parametrize("field", ["FeeCap", "MaxFee"])
def test_frame_fee_overflow(field: str) -> None:
    """Recognize both frame fee field names in the RLP decoder path."""
    message = (
        "rlp: input string too long for *uint256.Int, decoding into "
        f"(types.frameTransactionRLP).Fees.{field}"
    )
    assert ErigonExceptionMapper().message_to_exception(message) == [
        TransactionException.GASPRICE_OVERFLOW
    ]


@pytest.mark.parametrize(
    "fee, expected",
    [
        ("max", TransactionException.GASPRICE_OVERFLOW),
        ("priority", TransactionException.PRIORITY_OVERFLOW),
    ],
)
def test_frame_fee_above_128_bits(
    fee: str, expected: TransactionException
) -> None:
    """Map each 128-bit fee rejection to its own overflow exception."""
    message = f"frame transaction {fee} fee exceeds 128 bits"
    assert ErigonExceptionMapper().message_to_exception(message) == [expected]


@pytest.mark.parametrize(
    "message",
    [
        "rlp: input list has too many elements for types.FrameNonceKeys, "
        "decoding into (types.frameTransactionRLP).NonceKeys",
        "frame nonce keys must be empty",
    ],
)
def test_non_empty_frame_nonce_keys(message: str) -> None:
    """Map both decoding and validation errors to invalid frame format."""
    assert ErigonExceptionMapper().message_to_exception(message) == [
        TransactionException.TYPE_6_INVALID_FRAME_FORMAT
    ]


@pytest.mark.parametrize("field", ["Execution", "State"])
def test_frame_gas_limit_too_wide(field: str) -> None:
    """Label a frame gas limit the decoder rejects as too wide."""
    message = (
        "rlp: input string too long for uint64, decoding into "
        f"(types.frameTransactionRLP).Frames[2].Limits.{field}"
    )
    assert (
        TransactionException.TYPE_6_FIELD_WIDTH_EXCEEDED
        in ErigonExceptionMapper().message_to_exception(message)
    )
