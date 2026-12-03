"""Tests for XoneExceptionMapper."""

from typing import List, Tuple

import pytest

from execution_testing.client_clis.clis.xone import XoneExceptionMapper
from execution_testing.exceptions import (
    BlockException,
    ExceptionBase,
    TransactionException,
    UndefinedException,
)

# Verbatim xone error texts, each with an exception it must map to.
XONE_MESSAGES: List[Tuple[str, ExceptionBase]] = [
    (
        "transaction 0: transaction validation error: lack of funds "
        "(1000) for max fee (2000)",
        TransactionException.INSUFFICIENT_ACCOUNT_FUNDS,
    ),
    (
        "transaction 0: transaction validation error: gas floor (16777240) "
        "exceeds the gas limit (16777216)",
        TransactionException.INTRINSIC_GAS_BELOW_FLOOR_GAS_COST,
    ),
    (
        "transaction 0: transaction validation error: gas floor (16777240) "
        "exceeds the gas limit (16777216)",
        TransactionException.INTRINSIC_GAS_TOO_LOW,
    ),
    (
        "transaction 0: transaction validation error: call gas cost (1) "
        "exceeds the gas limit (0)",
        TransactionException.INTRINSIC_GAS_TOO_LOW,
    ),
    (
        "block access list exceeds size constraint: items=25, limit=24",
        BlockException.BLOCK_ACCESS_LIST_GAS_LIMIT_EXCEEDED,
    ),
    (
        "access list hash: header Some(0x01), executed Some(0x02)",
        BlockException.INVALID_BLOCK_ACCESS_LIST,
    ),
    ("blockhash mismatch", BlockException.INVALID_BLOCK_HASH),
]


@pytest.mark.parametrize("message,expected", XONE_MESSAGES)
def test_message_maps_to_exception(
    message: str, expected: ExceptionBase
) -> None:
    """A verbatim xone error text maps to its exception."""
    result = XoneExceptionMapper().message_to_exception(message)
    assert not isinstance(result, UndefinedException)
    assert expected in result


def test_short_block_access_list_text_is_mapped() -> None:
    """The short text for a non-canonical block access list is mapped."""
    result = XoneExceptionMapper().message_to_exception(
        "invalid block access list"
    )
    assert not isinstance(result, UndefinedException)
    assert BlockException.INVALID_BLOCK_ACCESS_LIST in result
    assert BlockException.INCORRECT_BLOCK_FORMAT in result
