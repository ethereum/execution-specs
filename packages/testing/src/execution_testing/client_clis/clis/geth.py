"""Go-ethereum Transition tool interface."""

import json
import re
import shlex
import shutil
import subprocess
import textwrap
from functools import cache
from pathlib import Path
from typing import Any, ClassVar, Dict, List, Optional

from execution_testing.exceptions import (
    BlockException,
    ExceptionBase,
    ExceptionMapper,
    TransactionException,
)
from execution_testing.fixtures import (
    BlockchainFixture,
    FixtureFormat,
    StateFixture,
)
from execution_testing.forks import Fork

from ..ethereum_cli import EthereumCLI
from ..fixture_consumer_tool import FixtureConsumerTool
from ..transition_tool import TransitionTool, dump_files_to_directory


class GethExceptionMapper(ExceptionMapper):
    """Translate between EEST exceptions and error strings returned by Geth."""

    mapping_substring: ClassVar[Dict[ExceptionBase, str]] = {
        TransactionException.SENDER_NOT_EOA: "sender not an eoa",
        TransactionException.GAS_ALLOWANCE_EXCEEDED: "gas limit reached",
        TransactionException.INSUFFICIENT_ACCOUNT_FUNDS: (
            "insufficient funds for gas * price + value"
        ),
        TransactionException.INTRINSIC_GAS_TOO_LOW: "intrinsic gas too low",
        TransactionException.INTRINSIC_GAS_BELOW_FLOOR_GAS_COST: (
            "insufficient gas for floor data gas cost"
        ),
        TransactionException.NONCE_IS_MAX: "nonce has max value",
        TransactionException.TYPE_3_TX_MAX_BLOB_GAS_ALLOWANCE_EXCEEDED: (
            "would exceed maximum allowance"
        ),
        TransactionException.INSUFFICIENT_MAX_FEE_PER_BLOB_GAS: (
            "max fee per blob gas less than block blob gas fee"
        ),
        TransactionException.INSUFFICIENT_MAX_FEE_PER_GAS: (
            "max fee per gas less than block base fee"
        ),
        TransactionException.PRIORITY_GREATER_THAN_MAX_FEE_PER_GAS: (
            "max priority fee per gas higher than max fee per gas"
        ),
        TransactionException.INVALID_CHAINID: "invalid chain id for signer",
        TransactionException.INVALID_SIGNATURE_VRS: (
            "invalid transaction v, r, s values"
        ),
        TransactionException.TYPE_1_TX_PRE_FORK: (
            "transaction type not supported"
        ),
        TransactionException.TYPE_2_TX_PRE_FORK: (
            "transaction type not supported"
        ),
        TransactionException.TYPE_3_TX_PRE_FORK: (
            "transaction type not supported"
        ),
        TransactionException.TYPE_3_TX_INVALID_BLOB_VERSIONED_HASH: (
            "has invalid hash version"
        ),
        # This message is the same as TYPE_3_TX_MAX_BLOB_GAS_ALLOWANCE_EXCEEDED
        TransactionException.TYPE_3_TX_BLOB_COUNT_EXCEEDED: (
            "blob transaction has too many blobs"
        ),
        TransactionException.TYPE_3_TX_ZERO_BLOBS: (
            "blob transaction missing blob hashes"
        ),
        TransactionException.TYPE_3_TX_WITH_FULL_BLOBS: (
            "unexpected blob sidecar in transaction at index"
        ),
        TransactionException.TYPE_3_TX_CONTRACT_CREATION: (
            "input string too short for common.Address, "
            "decoding into (types.BlobTx).To"
        ),
        TransactionException.TYPE_4_EMPTY_AUTHORIZATION_LIST: (
            "EIP-7702 transaction with empty auth list"
        ),
        TransactionException.TYPE_4_TX_CONTRACT_CREATION: (
            "input string too short for common.Address, "
            "decoding into (types.SetCodeTx).To"
        ),
        TransactionException.GAS_LIMIT_EXCEEDS_MAXIMUM: (
            "transaction gas limit too high"
        ),
        TransactionException.TYPE_4_TX_PRE_FORK: (
            "transaction type not supported"
        ),
        TransactionException.TYPE_6_TX_PRE_FORK: (
            "transaction type not supported"
        ),
        TransactionException.TYPE_6_INVALID_FRAME_FORMAT: (
            "invalid frame tx format"
        ),
        TransactionException.TYPE_6_INVALID_FRAME_EXECUTION: (
            "invalid frame execution"
        ),
        TransactionException.GASLIMIT_PRICE_PRODUCT_OVERFLOW: (
            "maximum transaction cost exceeds 256 bits"
        ),
        TransactionException.INITCODE_SIZE_EXCEEDED: (
            "max initcode size exceeded"
        ),
        TransactionException.NONCE_MISMATCH_TOO_LOW: "nonce too low",
        TransactionException.NONCE_MISMATCH_TOO_HIGH: "nonce too high",
        BlockException.INCORRECT_BLOB_GAS_USED: "blob gas used mismatch",
        BlockException.INCORRECT_EXCESS_BLOB_GAS: "invalid excessBlobGas",
        BlockException.INVALID_VERSIONED_HASHES: (
            "invalid number of versionedHashes"
        ),
        BlockException.INVALID_REQUESTS: "invalid requests hash",
        BlockException.SYSTEM_CONTRACT_EMPTY: "empty system contract",
        BlockException.SYSTEM_CONTRACT_CALL_FAILED: (
            "system call failed to execute:"
        ),
        BlockException.INVALID_BLOCK_HASH: "blockhash mismatch",
        BlockException.RLP_BLOCK_LIMIT_EXCEEDED: (
            "block RLP-encoded size exceeds maximum"
        ),
        BlockException.INVALID_BLOCK_ACCESS_LIST: "unequal",
        BlockException.INVALID_BASEFEE_PER_GAS: "invalid baseFee",
        BlockException.INVALID_BLOCK_TIMESTAMP_OLDER_THAN_PARENT: (
            "invalid timestamp"
        ),
        BlockException.INVALID_GASLIMIT: "invalid gas limit",
        BlockException.INVALID_BLOCK_NUMBER: "invalid block number",
        BlockException.EXTRA_DATA_TOO_BIG: "invalid extradata length",
        BlockException.INVALID_RECEIPTS_ROOT: "invalid receipt root hash",
        BlockException.INVALID_LOG_BLOOM: "invalid bloom",
        BlockException.INVALID_STATE_ROOT: "invalid merkle root",
        BlockException.GAS_USED_OVERFLOW: "bal validation failure",
    }
    mapping_regex: ClassVar[Dict[ExceptionBase, str]] = {
        # Geth rejects a frame transaction's fee past 256 bits while decoding
        # and one past 128 bits after it, without naming the field.
        TransactionException.GASPRICE_OVERFLOW: (
            r"invalid frame tx format: (?:rlp: value too large for uint256|"
            r"fees must fit in 128 bits)"
        ),
        TransactionException.PRIORITY_OVERFLOW: (
            r"invalid frame tx format: (?:rlp: value too large for uint256|"
            r"fees must fit in 128 bits)"
        ),
        # Geth decodes a frame's gas limits as 64-bit integers.
        TransactionException.TYPE_6_FIELD_WIDTH_EXCEEDED: (
            r"invalid frame tx format: rlp: input string too long for "
            r"uint64, decoding into \(types\.FrameTx\)\.Frames\[\d+\]"
            r"\.GasLimits\.(?:Execution|State)"
        ),
        # In-range r that is not an x-coordinate on the curve: the range
        # check passes and recovery itself fails.
        TransactionException.INVALID_SIGNATURE_VRS: r"recovery failed",
        # A transaction whose RLP has the wrong shape, such as a frame
        # transaction carried in its network wrapper, fails while decoding.
        BlockException.RLP_STRUCTURES_ENCODING: (
            r"rlp: expected input (string or byte|list) for"
        ),
        TransactionException.TYPE_3_TX_MAX_BLOB_GAS_ALLOWANCE_EXCEEDED: (
            r"blob gas used \d+ exceeds maximum allowance \d+"
        ),
        BlockException.BLOB_GAS_USED_ABOVE_LIMIT: (
            r"blob gas used \d+ exceeds maximum allowance \d+"
        ),
        BlockException.INVALID_GAS_USED_ABOVE_LIMIT: (
            r"invalid gasUsed: have \d+, gasLimit \d+"
        ),
        BlockException.INVALID_GAS_USED: (
            r"invalid gas used \(remote: \d+ local: \d+\)"
        ),
        BlockException.INVALID_DEPOSIT_EVENT_LAYOUT: (
            r"invalid requests hash|failed to parse deposit logs"
        ),
        # Geth does not validate the sizes or offsets of the deposit
        # contract logs. As a workaround we have set
        # INVALID_DEPOSIT_EVENT_LAYOUT equal to INVALID_REQUESTS.
        #
        # Although this is out of spec, it is understood that this
        # will not cause an issue so long as the mainnet/testnet
        # deposit contracts don't change.
        #
        # The offsets are checked second and the sizes are checked
        # third within the `is_valid_deposit_event_data` function:
        # https://eips.ethereum.org/EIPS/eip-6110#block-validity
        #
        # EELS definition for `is_valid_deposit_event_data`:
        # https://github.com/ethereum/execution-specs/blob/5ddb904fa7ba27daeff423e78466744c51e8cb6a/src/ethereum/forks/prague/requests.py#L51
        # BAL Exceptions
        BlockException.INVALID_BAL_HASH: (
            r"invalid block access list:|"
            r"access list hash mismatch"
        ),
        BlockException.INVALID_BLOCK_ACCESS_LIST: (
            r"difference between computed state diff and "
            r"BAL entry for account|"
            r"invalid block access list:|"
            r"computed state diff contained mutated accounts "
            r"which weren't reported in BAL|"
            r"BAL change not reported in computed|"
            r"additional mutations compared to BAL|"
            r"access list hash mismatch|"
            r"failed to decode BAL|"
            r"[bB][aA][lL] validation fail"
        ),
        BlockException.INCORRECT_BLOCK_FORMAT: (r"invalid block access list:"),
        BlockException.BLOCK_ACCESS_LIST_GAS_LIMIT_EXCEEDED: (
            r"block access list exceeds gas limit|"
            r"block access list exceeds size constraint"
        ),
        BlockException.GAS_USED_OVERFLOW: (r"gas limit reached"),
        TransactionException.INTRINSIC_GAS_TOO_LOW: (
            r"insufficient gas for floor data gas cost"
        ),
    }


class GethEvm(EthereumCLI):
    """go-ethereum `evm` base class."""

    default_binary = Path("evm")
    # `Besu evm ...` also names `evm`, so the name must lead the line.
    detect_binary_pattern = re.compile(r"^evm(\.exe)?\b")
    cached_version: Optional[str] = None
    trace: bool

    def __init__(
        self,
        binary: Optional[Path] = None,
        trace: bool = False,
    ):
        """Initialize the GethEvm class."""
        self.binary = binary if binary else self.default_binary
        self.trace = trace
        self._info_metadata: Optional[Dict[str, Any]] = {}

    def _run_command(self, command: List[str]) -> subprocess.CompletedProcess:
        try:
            return subprocess.run(
                command,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
        except Exception as e:
            raise Exception("Unexpected exception calling evm tool.") from e

    def _consume_debug_dump(
        self,
        command: List[str],
        result: subprocess.CompletedProcess,
        fixture_path: Path,
        debug_output_path: Path,
    ) -> None:
        # our assumption is that each command element is a string
        assert all(isinstance(x, str) for x in command), (
            f"Not all elements of 'command' list are strings: {command}"
        )
        assert len(command) > 0

        # replace last value with debug fixture path
        debug_fixture_path = str(debug_output_path / "fixtures.json")
        command[-1] = debug_fixture_path

        # ensure that flags with spaces are wrapped in double-quotes
        consume_direct_call = " ".join(shlex.quote(arg) for arg in command)

        consume_direct_script = textwrap.dedent(
            f"""\
            #!/bin/bash
            {consume_direct_call}
            """
        )
        dump_files_to_directory(
            debug_output_path,
            {
                "consume_direct_args.py": command,
                "consume_direct_returncode.txt": result.returncode,
                "consume_direct_stdout.txt": result.stdout,
                "consume_direct_stderr.txt": result.stderr,
                "consume_direct.sh+x": consume_direct_script,
            },
        )
        shutil.copyfile(fixture_path, debug_fixture_path)

    @cache  # noqa
    def help(self, subcommand: str | None = None) -> str:
        """Return the help string, optionally for a subcommand."""
        help_command = [str(self.binary)]
        if subcommand:
            help_command.append(subcommand)
        help_command.append("--help")
        return self._run_command(help_command).stdout


class GethTransitionTool(GethEvm, TransitionTool):
    """go-ethereum `evm` Transition tool interface wrapper class."""

    subcommand: Optional[str] = "t8n"
    trace: bool
    t8n_use_stream = True
    supports_opcode_count = True

    def __init__(
        self,
        *,
        exception_mapper: Optional[ExceptionMapper] = None,
        binary: Optional[Path] = None,
        trace: bool = False,
    ):
        """Initialize the GethTransitionTool class."""
        if not exception_mapper:
            exception_mapper = GethExceptionMapper()
        GethEvm.__init__(self, binary=binary, trace=trace)
        TransitionTool.__init__(
            self, binary=binary, exception_mapper=exception_mapper, trace=trace
        )
        help_command = [str(self.binary), str(self.subcommand), "--help"]
        result = self._run_command(help_command)
        if result.returncode != 0:
            raise Exception(
                "evm process unexpectedly returned a non-zero status "
                f"code: {result.returncode}. Stderr: {result.stderr}"
            )
        self.help_string = result.stdout

    def is_fork_supported(self, fork: Fork) -> bool:
        """
        Return True if the fork is supported by the tool.

        If the fork is a transition fork, we want to check the fork it
        transitions to.
        """
        return fork.transition_tool_name() in self.help_string


class GethFixtureConsumer(
    GethEvm,
    FixtureConsumerTool,
    fixture_formats=[StateFixture, BlockchainFixture],
):
    """Geth's implementation of the fixture consumer."""

    def consume_blockchain_test(
        self,
        fixture_path: Path,
        fixture_name: Optional[str] = None,
        debug_output_path: Optional[Path] = None,
    ) -> None:
        """
        Consume a single blockchain test.

        The `evm blocktest` command takes the `--run` argument which can be
        used to select a specific fixture from the fixture file when executing.
        """
        subcommand = "blocktest"
        global_options = []
        subcommand_options = []
        if debug_output_path:
            global_options += ["--verbosity", "100"]
            subcommand_options += ["--trace"]

        if fixture_name:
            subcommand_options += ["--run", re.escape(fixture_name)]

        command = (
            [str(self.binary)]
            + global_options
            + [subcommand]
            + subcommand_options
            + [str(fixture_path)]
        )

        result = self._run_command(command)

        if debug_output_path:
            self._consume_debug_dump(
                command, result, fixture_path, debug_output_path
            )

        if result.returncode != 0:
            raise Exception(
                f"Unexpected exit code:\n{' '.join(command)}\n\n"
                f"Error:\n{result.stderr}"
            )

        result_json = json.loads(result.stdout)
        if not isinstance(result_json, list):
            raise Exception(
                f"Unexpected result from evm blocktest: {result_json}"
            )

        if any(not test_result["pass"] for test_result in result_json):
            exception_text = "Blockchain test failed: \n" + "\n".join(
                f"{test_result['name']}: " + test_result["error"]
                for test_result in result_json
                if not test_result["pass"]
            )
            raise Exception(exception_text)

    @cache  # noqa
    def consume_state_test_file(
        self,
        fixture_path: Path,
        debug_output_path: Optional[Path] = None,
    ) -> List[Dict[str, Any]]:
        """
        Consume an entire state test file.

        The `evm statetest` will always execute all the tests contained in a
        file without the possibility of selecting a single test, so this
        function is cached in order to only call the command once and
        `consume_state_test` can simply select the result that was requested.
        """
        subcommand = "statetest"
        global_options: List[str] = []
        subcommand_options: List[str] = []
        if debug_output_path:
            global_options += ["--verbosity", "100"]
            subcommand_options += ["--trace"]

        command = (
            [str(self.binary)]
            + global_options
            + [subcommand]
            + subcommand_options
            + [str(fixture_path)]
        )
        result = self._run_command(command)

        if debug_output_path:
            self._consume_debug_dump(
                command, result, fixture_path, debug_output_path
            )

        if result.returncode != 0:
            raise Exception(
                f"Unexpected exit code:\n{' '.join(command)}\n\n"
                f"Error:\n{result.stderr}"
            )

        result_json = json.loads(result.stdout)
        if not isinstance(result_json, list):
            raise Exception(
                f"Unexpected result from evm statetest: {result_json}"
            )
        return result_json

    def consume_state_test(
        self,
        fixture_path: Path,
        fixture_name: Optional[str] = None,
        debug_output_path: Optional[Path] = None,
    ) -> None:
        """
        Consume a single state test.

        Uses the cached result from `consume_state_test_file` in order to not
        call the command every time and select a single result from there.
        """
        file_results = self.consume_state_test_file(
            fixture_path=fixture_path,
            debug_output_path=debug_output_path,
        )
        if fixture_name:
            test_result = [
                test_result
                for test_result in file_results
                if test_result["name"] == fixture_name
            ]
            assert len(test_result) < 2, (
                f"Multiple test results for {fixture_name}"
            )
            assert len(test_result) == 1, (
                f"Test result for {fixture_name} missing"
            )
            assert test_result[0]["pass"], (
                f"State test failed: {test_result[0]['error']}"
            )
        else:
            if any(not test_result["pass"] for test_result in file_results):
                exception_text = "State test failed: \n" + "\n".join(
                    f"{test_result['name']}: " + test_result["error"]
                    for test_result in file_results
                    if not test_result["pass"]
                )
                raise Exception(exception_text)

    def consume_fixture(
        self,
        fixture_format: FixtureFormat,
        fixture_path: Path,
        fixture_name: Optional[str] = None,
        debug_output_path: Optional[Path] = None,
    ) -> None:
        """
        Execute the appropriate geth fixture consumer for the fixture at
        `fixture_path`.
        """
        if fixture_format == BlockchainFixture:
            self.consume_blockchain_test(
                fixture_path=fixture_path,
                fixture_name=fixture_name,
                debug_output_path=debug_output_path,
            )
        elif fixture_format == StateFixture:
            self.consume_state_test(
                fixture_path=fixture_path,
                fixture_name=fixture_name,
                debug_output_path=debug_output_path,
            )
        else:
            raise Exception(
                f"Fixture format {fixture_format.format_name} "
                f"not supported by {self.binary}"
            )
