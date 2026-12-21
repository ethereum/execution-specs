"""Test the ethrex and Nimbus mappers on their block import rejections."""

from typing import Type

import pytest

from execution_testing.client_clis.clis.ethrex import EthrexExceptionMapper
from execution_testing.client_clis.clis.nimbus import NimbusExceptionMapper
from execution_testing.exceptions import (
    BlockException,
    ExceptionBase,
    ExceptionMapper,
    TransactionException,
)

ETHREX_HEADER = "Invalid Header, validation failed pre-execution: "


@pytest.mark.parametrize(
    "mapper,message,exception",
    [
        # ethrex's header checks before execution.
        (
            EthrexExceptionMapper,
            ETHREX_HEADER
            + "Block number is not one greater than parent number",
            BlockException.INVALID_BLOCK_NUMBER,
        ),
        (
            EthrexExceptionMapper,
            ETHREX_HEADER + "Timestamp is not greater than parent timestamp",
            BlockException.INVALID_BLOCK_TIMESTAMP_OLDER_THAN_PARENT,
        ),
        (
            EthrexExceptionMapper,
            ETHREX_HEADER + "Gas used is greater than gas limit",
            BlockException.INVALID_GAS_USED_ABOVE_LIMIT,
        ),
        # Nimbus's block import and Engine API wording, shaped as the
        # client formats each message.
        (
            NimbusExceptionMapper,
            "calculated excessBlobGas: 0 not equal header.excessBlobGas: 1",
            BlockException.INCORRECT_EXCESS_BLOB_GAS,
        ),
        (
            NimbusExceptionMapper,
            "calculated blobGas: 131072 not equal header.blobGasUsed: 0",
            BlockException.INCORRECT_BLOB_GAS_USED,
        ),
        (
            NimbusExceptionMapper,
            "requestsHash mismatch",
            BlockException.INVALID_REQUESTS,
        ),
        (
            NimbusExceptionMapper,
            "payload: Execution requests are not in strictly ascending order",
            BlockException.INVALID_REQUESTS,
        ),
        (
            NimbusExceptionMapper,
            "payload: Invalid execution request type",
            BlockException.INVALID_REQUESTS,
        ),
        (
            NimbusExceptionMapper,
            "payload: Execution request data must not be empty",
            BlockException.INVALID_REQUESTS,
        ),
        (
            NimbusExceptionMapper,
            "payload: Empty data for request type 1",
            BlockException.INVALID_REQUESTS,
        ),
        (
            NimbusExceptionMapper,
            "deposit wrong length: want 576, have 512",
            BlockException.INVALID_DEPOSIT_EVENT_LAYOUT,
        ),
        (
            NimbusExceptionMapper,
            "execution gas used exceeds limit, want: 30000, available: 21000",
            TransactionException.GAS_ALLOWANCE_EXCEEDED,
        ),
        (
            NimbusExceptionMapper,
            "state gas used exceeds limit, want: 30000, available: 21000",
            TransactionException.GAS_ALLOWANCE_EXCEEDED,
        ),
        (
            NimbusExceptionMapper,
            "gas used exceeds limit, want: 30000, available: 21000",
            TransactionException.GAS_ALLOWANCE_EXCEEDED,
        ),
        (
            NimbusExceptionMapper,
            "processDequeueWithdrawalRequests: execution reverted",
            BlockException.SYSTEM_CONTRACT_CALL_FAILED,
        ),
        (
            NimbusExceptionMapper,
            "processBuilderExitRequests: Opcode Dispatch Error: x, depth=0",
            BlockException.SYSTEM_CONTRACT_CALL_FAILED,
        ),
        (
            NimbusExceptionMapper,
            "processDequeueConsolidationRequests: No code found for "
            "withdrawal or consolidation requests contract",
            BlockException.SYSTEM_CONTRACT_EMPTY,
        ),
        (
            NimbusExceptionMapper,
            "Post-Osaka block exceeded MAX_RLP_BLOCK_SIZE",
            BlockException.RLP_BLOCK_LIMIT_EXCEEDED,
        ),
        (
            NimbusExceptionMapper,
            "Mismatched withdrawalsRoot blockNumber = 1",
            BlockException.INVALID_WITHDRAWALS_ROOT,
        ),
        (
            NimbusExceptionMapper,
            "gasUsed mismatch",
            BlockException.INVALID_GAS_USED,
        ),
        (
            NimbusExceptionMapper,
            "unexpected EIP-4844 blobGasUsed in block header",
            BlockException.INCORRECT_BLOCK_FORMAT,
        ),
        (
            NimbusExceptionMapper,
            "Post-Amsterdam block header must have slotNumber",
            BlockException.INCORRECT_BLOCK_FORMAT,
        ),
        (
            NimbusExceptionMapper,
            "payload: slotNumber appear before Amsterdam",
            BlockException.INCORRECT_BLOCK_FORMAT,
        ),
        (
            NimbusExceptionMapper,
            "payload: blobGasUsed appear before Cancun",
            BlockException.INCORRECT_BLOCK_FORMAT,
        ),
        (
            NimbusExceptionMapper,
            "payload: blobGasUsed is expected from execution payload",
            BlockException.INCORRECT_BLOCK_FORMAT,
        ),
        (
            NimbusExceptionMapper,
            "payload: Failed to decode BAL in payload: bad list",
            BlockException.INVALID_BLOCK_ACCESS_LIST,
        ),
        (
            NimbusExceptionMapper,
            "invalid tx: nonce at maximum",
            TransactionException.NONCE_IS_MAX,
        ),
        (
            NimbusExceptionMapper,
            "invalid tx: Intrinsic execution or calldata floor exceeds "
            "TX_MAX_GAS_LIMIT=16777216, require=16777217",
            TransactionException.INTRINSIC_GAS_TOO_LOW,
        ),
        (
            NimbusExceptionMapper,
            "invalid tx: not enough gas to perform calculation. "
            "avail=21000, require=21001",
            TransactionException.INTRINSIC_GAS_TOO_LOW,
        ),
        (
            NimbusExceptionMapper,
            "invalid tx: not enough gas to perform calculation. "
            "avail=21000, require=21001",
            TransactionException.INTRINSIC_GAS_BELOW_FLOOR_GAS_COST,
        ),
        (
            NimbusExceptionMapper,
            "invalid tx: gas limit exceeds TX_MAX_TOTAL_GAS_LIMIT 1^32 - 1",
            TransactionException.GAS_LIMIT_EXCEEDS_MAXIMUM,
        ),
        (
            NimbusExceptionMapper,
            "invalid tx: maxFee is smaller than maxPriorityFee. "
            "maxFee=1, maxPriorityFee=2",
            TransactionException.PRIORITY_GREATER_THAN_MAX_FEE_PER_GAS,
        ),
        (
            NimbusExceptionMapper,
            "invalid tx: initcode size exceeds EIP-3860 maximum",
            TransactionException.INITCODE_SIZE_EXCEEDED,
        ),
    ],
)
def test_block_import_rejection_maps(
    mapper: Type[ExceptionMapper], message: str, exception: ExceptionBase
) -> None:
    """Each block import rejection reads as the exception it stands for."""
    mapped = mapper().message_to_exception(message)
    assert isinstance(mapped, list), mapped
    assert exception in mapped
