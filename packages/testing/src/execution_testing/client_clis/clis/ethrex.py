"""Ethrex execution client transition tool."""

import re
import subprocess
from pathlib import Path
from typing import FrozenSet, Optional

from execution_testing.exceptions import (
    BlockException,
    ExceptionMapper,
    TransactionException,
)
from execution_testing.forks import Fork

from ..transition_tool import TransitionTool


class EthrexExceptionMapper(ExceptionMapper):
    """Ethrex exception mapper."""

    mapping_substring = {
        BlockException.INVALID_GASLIMIT: (
            "Gas limit changed more than allowed from the parent"
        ),
        BlockException.INVALID_BLOCK_NUMBER: (
            "Block number is not one greater than parent number"
        ),
        BlockException.INVALID_BLOCK_TIMESTAMP_OLDER_THAN_PARENT: (
            "Timestamp is not greater than parent timestamp"
        ),
        BlockException.INVALID_GAS_USED_ABOVE_LIMIT: (
            "Gas used is greater than gas limit"
        ),
        TransactionException.TYPE_3_TX_MAX_BLOB_GAS_ALLOWANCE_EXCEEDED: (
            "Exceeded MAX_BLOB_GAS_PER_BLOCK"
        ),
        TransactionException.INVALID_CHAINID: (
            "Transaction has invalid chain id"
        ),
        BlockException.INVALID_DEPOSIT_EVENT_LAYOUT: (
            "Invalid deposit request layout"
        ),
        BlockException.INVALID_REQUESTS: (
            "Requests hash does not match the one in "
            "the header after executing"
        ),
        BlockException.INVALID_RECEIPTS_ROOT: (
            "Receipts Root does not match the one in "
            "the header after executing"
        ),
        BlockException.INVALID_STATE_ROOT: (
            "World State Root does not match the one in "
            "the header after executing"
        ),
        BlockException.GAS_USED_OVERFLOW: "Gas allowance exceeded",
        BlockException.INVALID_BLOCK_ACCESS_LIST: (
            "Block access list hash does not match the one in "
            "the header after executing"
        ),
        BlockException.INVALID_BAL_HASH: (
            "Block access list hash does not match the one in "
            "the header after executing"
        ),
        BlockException.INCORRECT_BLOCK_FORMAT: (
            "not in strictly ascending order for"
        ),
        BlockException.BLOCK_ACCESS_LIST_GAS_LIMIT_EXCEEDED: (
            "Block access list exceeds gas limit"
        ),
        BlockException.INVALID_GAS_USED: (
            "Gas used doesn't match value in header"
        ),
        BlockException.INCORRECT_BLOB_GAS_USED: (
            "Blob gas used doesn't match value in header"
        ),
        BlockException.INVALID_BASEFEE_PER_GAS: (
            "Base fee per gas is incorrect"
        ),
        # EIP-8141 keeps both fee fields below 2**128 and ethrex decodes
        # them as u128, so it rejects a wider fee while decoding the field
        # rather than while validating the transaction.
        TransactionException.PRIORITY_OVERFLOW: (
            "Error decoding field 'max_priority_fee_per_gas'"
        ),
    }
    mapping_regex = {
        # The frame transaction names its fee cap `max_fee`, the other
        # transaction types `max_fee_per_gas`.
        TransactionException.GASPRICE_OVERFLOW: (
            r"Error decoding field 'max_fee(_per_gas)?'"
        ),
        TransactionException.INVALID_SIGNATURE_VRS: (
            r"Couldn't recover addresses with error: "
            r"(invalid signature|recovery failed)|"
            r"Error decoding field 'signature_y_parity' of type bool: "
            r"MalformedBoolean"
        ),
        TransactionException.PRIORITY_GREATER_THAN_MAX_FEE_PER_GAS: (
            r"(?i)priority fee.* is greater than max fee.*"
        ),
        TransactionException.TYPE_4_EMPTY_AUTHORIZATION_LIST: (
            r"(?i)empty authorization list"
        ),
        TransactionException.SENDER_NOT_EOA: (
            r"reject transactions from senders with deployed code|"
            r"Sender account .* shouldn't be a contract"
        ),
        TransactionException.NONCE_MISMATCH_TOO_LOW: (
            r"nonce \d+ too low, expected \d+|Nonce mismatch.*"
        ),
        TransactionException.NONCE_MISMATCH_TOO_HIGH: r"Nonce mismatch.*",
        TransactionException.TYPE_3_TX_MAX_BLOB_GAS_ALLOWANCE_EXCEEDED: (
            r"blob gas used \d+ exceeds maximum allowance \d+"
        ),
        TransactionException.TYPE_3_TX_ZERO_BLOBS: (
            r"blob transactions present in pre-cancun payload|empty blobs|"
            r"Type 3 transaction without blobs"
        ),
        TransactionException.TYPE_3_TX_INVALID_BLOB_VERSIONED_HASH: (
            r"blob version not supported|Invalid blob versioned hash"
        ),
        TransactionException.TYPE_2_TX_PRE_FORK: (
            r"Type 2 transactions are not supported before the London fork"
        ),
        TransactionException.TYPE_3_TX_PRE_FORK: (
            r"blob versioned hashes not supported|"
            r"Type 3 transactions are not supported before the Cancun fork"
        ),
        TransactionException.TYPE_4_TX_CONTRACT_CREATION: (
            r"unexpected length|Contract creation in type 4 transaction|"
            r"Error decoding field 'to' of type primitive_types::H160: "
            r"InvalidLength"
        ),
        TransactionException.TYPE_3_TX_CONTRACT_CREATION: (
            r"unexpected length|Contract creation in type 3 transaction|"
            r"Error decoding field 'to' of type primitive_types::H160: "
            r"InvalidLength"
        ),
        TransactionException.TYPE_4_TX_PRE_FORK: (
            r"eip 7702 transactions present in pre-prague payload|"
            r"Type 4 transactions are not supported before the Prague fork"
        ),
        TransactionException.INSUFFICIENT_ACCOUNT_FUNDS: (
            r"lack of funds \(\d+\) for max fee \(\d+\)|"
            r"Insufficient account funds"
        ),
        TransactionException.INTRINSIC_GAS_TOO_LOW: (
            r"gas floor exceeds the gas limit|"
            r"call gas cost exceeds the gas limit|"
            r"Transaction gas limit lower than the minimum gas cost "
            r"to execute the transaction|"
            r"Transaction gas limit lower than the gas cost floor "
            r"for calldata tokens"
        ),
        TransactionException.INTRINSIC_GAS_BELOW_FLOOR_GAS_COST: (
            r"Transaction gas limit lower than the gas cost floor "
            r"for calldata tokens"
        ),
        TransactionException.INSUFFICIENT_MAX_FEE_PER_GAS: (
            r"gas price is less than basefee|"
            r"Insufficient max fee per gas"
        ),
        TransactionException.INSUFFICIENT_MAX_FEE_PER_BLOB_GAS: (
            r"blob gas price is greater than max fee per blob gas|"
            r"Insufficient max fee per blob gas.*"
        ),
        TransactionException.INITCODE_SIZE_EXCEEDED: (
            r"create initcode size limit|Initcode size exceeded.*"
        ),
        TransactionException.NONCE_IS_MAX: (r"Nonce is max"),
        TransactionException.GAS_ALLOWANCE_EXCEEDED: (
            r"Gas allowance exceeded.*"
        ),
        BlockException.GAS_USED_OVERFLOW: (r"Gas allowance exceeded.*"),
        TransactionException.TYPE_3_TX_BLOB_COUNT_EXCEEDED: (
            r"Blob count exceeded.*"
        ),
        TransactionException.GASLIMIT_PRICE_PRODUCT_OVERFLOW: (
            r"Invalid transaction: Gas limit price product overflow.*"
        ),
        TransactionException.GAS_LIMIT_EXCEEDS_MAXIMUM: (
            r"Invalid transaction: "
            r"Transaction gas limit exceeds maximum.*"
        ),
        BlockException.INVALID_DEPOSIT_EVENT_LAYOUT: (
            r"Invalid deposit request layout|BAL validation failed.*"
        ),
        BlockException.SYSTEM_CONTRACT_CALL_FAILED: (r"System call failed.*"),
        BlockException.SYSTEM_CONTRACT_EMPTY: (
            r"System contract:.* has no code after deployment"
        ),
        BlockException.INCORRECT_BLOB_GAS_USED: (
            r"Blob gas used doesn't match value in header"
        ),
        BlockException.RLP_STRUCTURES_ENCODING: (
            r"Error decoding field '\D+' of type \w+.*"
        ),
        BlockException.INCORRECT_EXCESS_BLOB_GAS: (
            r".* Excess blob gas is incorrect"
        ),
        BlockException.INVALID_BLOCK_HASH: (
            r"Invalid block hash. Expected \w+, got \w+"
        ),
        BlockException.RLP_BLOCK_LIMIT_EXCEEDED: (
            r"Maximum block size exceeded.*"
        ),
        BlockException.INVALID_BAL_HASH: r"BAL validation failed",
        BlockException.INVALID_BLOCK_ACCESS_LIST: (
            r"Block access list contains index \d+ "
            r"exceeding max valid index \d+|"
            r"Failed to RLP decode BAL|"
            r"Block access list .+ not in strictly ascending order.*|"
            r"Block access list .+ has an empty change set|"
            r"BAL validation failed for (tx \d+|system_tx|withdrawal): .*|"
            r"BAL validation failed: .*|"
            r"absent from BAL|"
            r"Block access list slot .+ is in both "
            r"storage_changes and storage_reads.*|"
            r"Invalid block hash"
        ),
        BlockException.INCORRECT_BLOCK_FORMAT: (
            r"Block access list hash does not match "
            r"the one in the header after executing|"
            r"Block access list contains index \d+ "
            r"exceeding max valid index \d+|"
            r"Failed to RLP decode BAL|"
            r"Block access list accounts not in strictly ascending order.*"
        ),
        # `validate_static_constraints` names the EIP-8141 rule it failed, so
        # the reason follows the prefix. Two other shapes reach the same
        # conclusion: ethrex checks signature-entry structure inside signature
        # validation rather than static validation, and a frame or signature
        # field too wide for its type is rejected while decoding.
        TransactionException.TYPE_6_INVALID_FRAME_FORMAT: (
            r"Invalid frame transaction format: .*|"
            r"Invalid frame transaction: signature validation failed|"
            r"Error decoding field 'frames' of type .*|"
            r"Error decoding field 'signatures' of type .*"
        ),
        TransactionException.TYPE_6_INVALID_FRAME_EXECUTION: (
            r"Invalid frame transaction: VERIFY frame did not call APPROVE "
            r"or payer not approved|"
            r"Invalid frame transaction: the claim of a proof frame does "
            r"not hold"
        ),
        # A frame field too wide for its type fails while the frame list
        # decodes, as an undefined mode or flag does, and a nonce key too
        # wide while the key list decodes.
        TransactionException.TYPE_6_FIELD_WIDTH_EXCEEDED: (
            r"Error decoding field 'frames' of type .*|"
            r"Error decoding field 'nonce_keys' of type .*"
        ),
    }


class EthrexTransitionTool(TransitionTool):
    """Ethrex `ethrex-evm t8n` Transition tool interface wrapper class."""

    default_binary = Path("ethrex-evm")
    detect_binary_pattern = re.compile(r"^ethrex-evm\b")
    version_flag: str = "--version"
    subcommand: Optional[str] = "t8n"
    t8n_use_stream = True

    supported_forks_pattern = re.compile(
        r"^Supported forks: (.+)$", re.MULTILINE
    )
    opcode_count_flag = "--opcode.count"

    binary: Path
    cached_version: Optional[str] = None
    trace: bool
    supported_forks: FrozenSet[str]

    def __init__(
        self,
        *,
        binary: Optional[Path] = None,
        trace: bool = False,
    ):
        """Initialize the Ethrex Transition tool interface."""
        if trace:
            raise Exception(
                "ethrex-evm's t8n has no `--trace` flag, so it cannot "
                "collect traces. Fill without `--traces`."
            )
        super().__init__(
            exception_mapper=EthrexExceptionMapper(),
            binary=binary,
            trace=trace,
        )
        help_command = [str(self.binary), str(self.subcommand), "--help"]
        try:
            result = subprocess.run(
                help_command, capture_output=True, text=True
            )
        except Exception as e:
            raise Exception(
                f"Unexpected exception calling ethrex-evm: {e}."
            ) from e
        if result.returncode != 0:
            raise Exception(
                "ethrex-evm process unexpectedly returned a non-zero status "
                f"code: {result.returncode}. Stderr: {result.stderr}"
            )
        supported_forks = self.supported_forks_pattern.search(result.stdout)
        if supported_forks is None:
            raise Exception(
                "ethrex-evm's t8n help does not list the supported forks, "
                "so there is no way to know which forks it can fill. "
                f"Help output: {result.stdout}"
            )
        self.supported_forks = frozenset(
            name.strip() for name in supported_forks.group(1).split(",")
        )
        # Only the builds that list the flag can count opcodes.
        self.supports_opcode_count = self.opcode_count_flag in result.stdout

    def is_fork_supported(self, fork: Fork) -> bool:
        """
        Return True if the fork is supported by the tool.

        The tool lists the forks it supports in the help of its `t8n`
        subcommand. It only supports forks from the Merge onwards.
        """
        return fork.transition_tool_name() in self.supported_forks
