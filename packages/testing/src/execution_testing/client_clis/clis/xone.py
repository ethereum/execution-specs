"""xone (xOneRS) exception mapper."""

from execution_testing.exceptions import (
    BlockException,
    ExceptionMapper,
    TransactionException,
)


class XoneExceptionMapper(ExceptionMapper):
    """Map xone Engine API validationError text to EEST exceptions."""

    mapping_substring = {
        TransactionException.INSUFFICIENT_ACCOUNT_FUNDS: "lack of funds",
        TransactionException.INITCODE_SIZE_EXCEEDED: (
            "create initcode size limit"
        ),
        TransactionException.INTRINSIC_GAS_BELOW_FLOOR_GAS_COST: "gas floor (",
        TransactionException.INTRINSIC_GAS_TOO_LOW: "call gas cost (",
        TransactionException.GAS_ALLOWANCE_EXCEEDED: "gas limit reached",
        BlockException.GAS_USED_OVERFLOW: "gas limit reached",
        BlockException.BLOCK_ACCESS_LIST_GAS_LIMIT_EXCEEDED: (
            "block access list exceeds size constraint"
        ),
        # xone returns this short text from engine newPayload when the
        # payload's blockAccessList is present but is not canonical RLP:
        # decode fails, or a round-trip re-encode differs. That covers
        # malformed RLP and non-minimal scalar encodings
        # (INVALID_BLOCK_ACCESS_LIST), and also a duplicate or
        # mis-ordered account list (INCORRECT_BLOCK_FORMAT). A hash
        # mismatch uses a different string, mapped by regex below.
        BlockException.INVALID_BLOCK_ACCESS_LIST: "invalid block access list",
        BlockException.INCORRECT_BLOCK_FORMAT: "invalid block access list",
        BlockException.INVALID_BLOCK_HASH: "blockhash mismatch",
        BlockException.INVALID_BAL_HASH: "blockhash mismatch",
    }
    mapping_regex = {
        TransactionException.INTRINSIC_GAS_BELOW_FLOOR_GAS_COST: (
            r"gas floor \(.+\) exceeds the gas limit \(.+\)"
        ),
        TransactionException.INTRINSIC_GAS_TOO_LOW: (
            r"call gas cost \(.+\) exceeds the gas limit \(.+\)|"
            r"gas floor \(.+\) exceeds the gas limit \(.+\)"
        ),
        TransactionException.INSUFFICIENT_ACCOUNT_FUNDS: (
            r"lack of funds \(.+\) for max fee \(.+\)"
        ),
        BlockException.BLOCK_ACCESS_LIST_GAS_LIMIT_EXCEEDED: (
            r"block access list exceeds size constraint: items=\d+, limit=\d+"
        ),
        BlockException.INVALID_BLOCK_ACCESS_LIST: (
            r"access list hash: header Some\(0x[0-9a-fA-F]+\), "
            r"executed Some\(0x[0-9a-fA-F]+\)"
        ),
    }
