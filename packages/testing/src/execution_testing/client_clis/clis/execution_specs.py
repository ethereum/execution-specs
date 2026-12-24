"""
Ethereum Specs EVM Transition Tool Interface.
"""

from pathlib import Path
from typing import TYPE_CHECKING, Any, ClassVar, Dict, List, Optional

from typing_extensions import override

from execution_testing.client_clis.cli_types import (
    OpcodeCount,
    Traces,
    TransactionTraces,
    TransitionToolOutput,
)
from execution_testing.client_clis.file_utils import (
    dump_files_to_directory,
)
from execution_testing.client_clis.transition_tool import (
    Profiler,
    TransitionTool,
    model_dump_config,
)
from execution_testing.exceptions import (
    BlockException,
    ExceptionBase,
    ExceptionMapper,
    TransactionException,
)
from execution_testing.forks import Fork
from execution_testing.test_types import TransactionReceipt

if TYPE_CHECKING:
    from execution_testing.evm_tools.t8n import ForkCache
    from execution_testing.evm_tools.t8n.evm_trace.eip3155 import (
        Eip3155Tracer,
    )


class ExecutionSpecsTransitionTool(TransitionTool):
    """Implementation of the EELS T8N for execution-spec-tests."""

    supports_opcode_count = True
    supports_blob_params: ClassVar[bool] = True

    def __init__(
        self,
        *,
        binary: Optional[Path] = None,
        trace: bool = False,
    ):
        """Initialize the EELS Transition Tool interface."""
        del binary  # EELS doesn't use an external binary
        self.exception_mapper = ExecutionSpecsExceptionMapper()
        self.trace = trace
        self._info_metadata: Optional[Dict[str, Any]] = {}
        # Defer importing the `ethereum` package (see `fork_cache` and
        # `version`) until the tool is actually used. The tool is constructed
        # during `pytest_configure`, which on xdist workers runs *before*
        # pytest-cov starts the worker's coverage session; importing `ethereum`
        # here would make coverage report it as "module-not-measured".
        self._fork_cache: Optional["ForkCache"] = None

    @property
    def fork_cache(self) -> "ForkCache":
        """Lazily import and instantiate the EELS fork cache on first use."""
        if self._fork_cache is None:
            from execution_testing.evm_tools.t8n import ForkCache

            self._fork_cache = ForkCache()
        return self._fork_cache

    @override
    def shutdown(self) -> None:
        if self._fork_cache is not None:
            self._fork_cache.__exit__()

    def version(self) -> str:
        """Version of the t8n tool."""
        if self.cached_version is None:
            # Use package metadata rather than `ethereum.__version__` to
            # avoid importing `ethereum` here (see `__init__` for why it must
            # stay lazy).
            from importlib.metadata import version

            self.cached_version = version("ethereum-execution")
        return self.cached_version

    def is_fork_supported(self, fork: Fork) -> bool:
        """Return True if the fork is supported by the tool."""
        from ethereum_spec_tools.utils import get_supported_forks

        return fork.transition_tool_name() in get_supported_forks()

    def _evaluate(
        self,
        *,
        transition_tool_data: TransitionTool.TransitionToolData,
        debug_output_path: Path | None,
        slow_request: bool,
        profiler: Profiler,
    ) -> TransitionToolOutput:
        """
        Evaluate using the EELS T8N entry point in-process.

        ``transition_tool_data`` is handed to ``T8N`` as-is — fork,
        chain_id, reward, state_test, blob_schedule all flow through
        — and ``T8N.run()`` returns the ``TransitionToolOutput``
        directly.
        """
        from execution_testing.evm_tools.t8n import T8N
        from execution_testing.evm_tools.t8n.evm_trace.bal_witness import (
            BalWitnessTracer,
        )
        from execution_testing.evm_tools.t8n.evm_trace.count import (
            CountTracer,
        )
        from execution_testing.evm_tools.t8n.evm_trace.eip3155 import (
            Eip3155Tracer,
        )
        from execution_testing.evm_tools.t8n.evm_trace.group import (
            GroupTracer,
        )

        del slow_request, profiler

        eip3155_tracer: Eip3155Tracer | None = None
        tracers = None
        if self.trace:
            # Keep the traces in memory, they are only written to disk
            # when there is a debug output directory.
            eip3155_tracer = Eip3155Tracer(
                trace_memory=True,
                trace_stack=True,
                trace_return_data=True,
                output_basedir=None,
            )
            tracers = GroupTracer()
            tracers.add(eip3155_tracer)

        fork = transition_tool_data.fork
        count_tracer = None
        # The invariant checks excuse an ether or nonce shortfall only
        # when SELFDESTRUCT ran, and only on forks where it can cause one.
        if self.supports_opcode_count and (
            self.opcode_count is not None
            or (
                self.invariant_checks
                and (
                    fork.selfdestruct_burns_balance()
                    or fork.selfdestruct_deletes_existing_accounts()
                )
            )
        ):
            count_tracer = CountTracer()
            if tracers is None:
                tracers = GroupTracer()
            tracers.add(count_tracer)

        bal_tracer = None
        if (
            self.invariant_checks
            and not transition_tool_data.state_test
            and fork.header_bal_hash_required()
        ):
            bal_tracer = BalWitnessTracer()
            if tracers is None:
                tracers = GroupTracer()
            tracers.add(bal_tracer)

        t8n = T8N(
            transition_tool_data,
            cache=self.fork_cache,
            tracers=tracers,
            exception_mapper=self.exception_mapper,
        )
        output = t8n.run()

        if count_tracer is not None:
            output.result.opcode_count = OpcodeCount.model_validate(
                count_tracer.results()
            )

        if bal_tracer is not None:
            output.bal_witness = bal_tracer.witness()

        if debug_output_path:
            dump_files_to_directory(
                debug_output_path,
                {
                    "input/alloc.json": transition_tool_data.alloc,
                    "input/env.json": transition_tool_data.env,
                    "input/txs.json": [
                        tx.model_dump(mode="json", **model_dump_config)
                        for tx in transition_tool_data.txs
                    ],
                },
            )

            dump_files_to_directory(
                debug_output_path,
                {
                    "output/alloc.json": output.alloc,
                    "output/result.json": output.result,
                },
            )

        if eip3155_tracer is not None:
            output.result.traces = self.collect_in_memory_traces(
                output.result.receipts, eip3155_tracer, debug_output_path
            )

        return output

    def collect_in_memory_traces(
        self,
        receipts: List[TransactionReceipt],
        tracer: "Eip3155Tracer",
        debug_output_path: Path | None,
    ) -> Traces:
        """
        Collect the traces kept in memory by `tracer` and store them in the
        traces list, writing them to `debug_output_path` if given.
        """
        from execution_testing.evm_tools.t8n.evm_trace.eip3155 import (
            FinalTrace,
            output_traces,
            trace_to_dict,
        )

        traces: Traces = Traces(root=[])
        for i, receipt in enumerate(receipts):
            tx_traces = None
            if receipt.transaction_hash is not None:
                tx_hash = bytes(receipt.transaction_hash)
                tx_traces = tracer.finished_traces.get((i, tx_hash))
            if tx_traces is None:
                # Transaction was rejected mid-processing (e.g. EIP-3607
                # collision): the receipt exists but the tracer's
                # TransactionEnd event never fired. Record an empty trace
                # for this tx, and write an empty file to the dump dir so
                # a later --verify-traces run loads the same number of
                # transactions from disk.
                traces.append(TransactionTraces(traces=[]))
                if debug_output_path:
                    trace_file_name = (
                        f"trace-{i}-{receipt.transaction_hash}.jsonl"
                    )
                    (debug_output_path / trace_file_name).write_text("")
                continue
            if debug_output_path:
                output_traces(tx_traces, i, tx_hash, str(debug_output_path))
            transaction: Dict[str, Any] = {"traces": []}
            for trace in tx_traces:
                if isinstance(trace, FinalTrace):
                    transaction |= trace_to_dict(trace)
                elif not trace.precompile:
                    transaction["traces"].append(trace_to_dict(trace))
            traces.append(TransactionTraces.model_validate(transaction))
        self.append_traces(traces)
        return traces

    @classmethod
    def is_installed(cls, binary_path: Optional[Path] = None) -> bool:
        """ExecutionSpecs is always installed."""
        del binary_path
        return True


class ExecutionSpecsExceptionMapper(ExceptionMapper):
    """
    Translate between EEST exceptions and error strings returned by
    ExecutionSpecs.
    """

    mapping_substring: ClassVar[Dict[ExceptionBase, str]] = {
        TransactionException.TYPE_4_EMPTY_AUTHORIZATION_LIST: (
            "EmptyAuthorizationListError"
        ),
        TransactionException.SENDER_NOT_EOA: "InvalidSenderError",
        TransactionException.TYPE_4_TX_CONTRACT_CREATION: (
            "TransactionTypeContractCreationError("
            "'transaction type `SetCodeTransaction` not allowed to "
            "create contracts')"
        ),
        TransactionException.INSUFFICIENT_ACCOUNT_FUNDS: (
            "InsufficientBalanceError"
        ),
        TransactionException.TYPE_3_TX_MAX_BLOB_GAS_ALLOWANCE_EXCEEDED: (
            "BlobGasLimitExceededError"
        ),
        TransactionException.INSUFFICIENT_MAX_FEE_PER_BLOB_GAS: (
            "InsufficientMaxFeePerBlobGasError"
        ),
        TransactionException.TYPE_3_TX_INVALID_BLOB_VERSIONED_HASH: (
            "InvalidBlobVersionedHashError"
        ),
        # This message is the same as TYPE_3_TX_MAX_BLOB_GAS_ALLOWANCE_EXCEEDED
        TransactionException.TYPE_3_TX_BLOB_COUNT_EXCEEDED: (
            "BlobCountExceededError"
        ),
        TransactionException.TYPE_3_TX_ZERO_BLOBS: "NoBlobDataError",
        TransactionException.INSUFFICIENT_MAX_FEE_PER_GAS: (
            "InsufficientMaxFeePerGasError"
        ),
        TransactionException.INTRINSIC_GAS_TOO_LOW: (
            "InsufficientTransactionGasError"
        ),
        TransactionException.INTRINSIC_GAS_BELOW_FLOOR_GAS_COST: (
            "InsufficientTransactionGasError"
        ),
        TransactionException.INVALID_SIGNATURE_VRS: (
            "InvalidSignatureError('bad"
        ),
        TransactionException.INVALID_CHAINID: ("WrongChainId"),
        TransactionException.INITCODE_SIZE_EXCEEDED: "InitCodeTooLargeError",
        TransactionException.PRIORITY_GREATER_THAN_MAX_FEE_PER_GAS: (
            "PriorityFeeGreaterThanMaxFeeError"
        ),
        TransactionException.PRIORITY_OVERFLOW: (
            "FeeOverflowError('Max priority fee per gas too high')"
        ),
        TransactionException.GASLIMIT_PRICE_PRODUCT_OVERFLOW: (
            "MaxCostOverflowError"
        ),
        TransactionException.NONCE_MISMATCH_TOO_HIGH: (
            "NonceMismatchError('nonce too high')"
        ),
        TransactionException.NONCE_MISMATCH_TOO_LOW: (
            "NonceMismatchError('nonce too low')"
        ),
        TransactionException.TYPE_3_TX_CONTRACT_CREATION: (
            "TransactionTypeContractCreationError("
            "'transaction type `BlobTransaction` not allowed to "
            "create contracts')"
        ),
        TransactionException.NONCE_IS_MAX: "NonceOverflowError",
        TransactionException.GAS_ALLOWANCE_EXCEEDED: (
            "GasUsedExceedsLimitError"
        ),
        TransactionException.GAS_LIMIT_EXCEEDS_MAXIMUM: (
            "TransactionGasLimitExceededError"
        ),
        BlockException.SYSTEM_CONTRACT_EMPTY: "System contract address",
        BlockException.SYSTEM_CONTRACT_CALL_FAILED: "call failed:",
        BlockException.INVALID_DEPOSIT_EVENT_LAYOUT: "deposit",
        BlockException.BLOCK_ACCESS_LIST_GAS_LIMIT_EXCEEDED: (
            "Block access list exceeds gas limit"
        ),
        TransactionException.LOG_MISMATCH: "LogMismatchError",
        TransactionException.TYPE_6_INVALID_FRAME_FORMAT: (
            "InvalidFrameError"
        ),
        TransactionException.TYPE_6_INVALID_FRAME_EXECUTION: (
            "FrameTransactionExecutionError"
        ),
    }
    mapping_regex: ClassVar[Dict[ExceptionBase, str]] = {
        # An in-range r that is not the x-coordinate of any secp256k1 point:
        # recovery has no solution, so the transaction has no sender. Distinct
        # from the "bad r"/"bad s"/"bad v" range failures in
        # mapping_substring, and raised from ethereum.crypto.elliptic_curve
        # rather than from the transaction validation itself.
        TransactionException.INVALID_SIGNATURE_VRS: (
            r"InvalidSignatureError\('r is not the x-coordinate"
        ),
        # A frame transaction's `max_fee` budget falling short raises
        # its own error, next to the per-gas one in mapping_substring.
        TransactionException.INSUFFICIENT_MAX_FEE_PER_GAS: (
            r"InsufficientMaxFeeError"
        ),
        # The per-gas fee cap of the regular types and the `max_fee`
        # budget of frame transactions overflow alike.
        TransactionException.GASPRICE_OVERFLOW: (
            r"FeeOverflowError\('Max fee (per gas )?too high'\)"
        ),
        TransactionException.TYPE_1_TX_PRE_FORK: (
            r"module '.*transactions' has no attribute "
            r"'AccessListTransaction'|"
            r"transaction type 1 is not supported in .*"
        ),
        TransactionException.TYPE_2_TX_PRE_FORK: (
            r"'.*transactions' has no attribute 'FeeMarketTransaction'|"
            r"transaction type 2 is not supported in .*"
        ),
        TransactionException.TYPE_3_TX_PRE_FORK: (
            r"module '.*transactions' has no attribute 'BlobTransaction'|"
            r"transaction type 3 is not supported in .*"
        ),
        TransactionException.TYPE_4_TX_PRE_FORK: (
            r"'.*transactions' has no attribute 'SetCodeTransaction'|"
            r"transaction type 4 is not supported in .*"
        ),
        # Frame-count violations are static frame transaction format
        # errors, but ExecutionSpecs raises them as a dedicated
        # exception class rather than InvalidFrameError.
        # The "invalid frame ... field" messages come from the t8n
        # transaction loader for field values the transaction types
        # reject as they are constructed (undefined modes, flags, or
        # schemes), which on a real client fail to decode.
        TransactionException.TYPE_6_INVALID_FRAME_FORMAT: (
            r"FrameCountError|invalid frame (signature )?field"
        ),
        # The t8n transaction loader's message for an integer wider
        # than the type of its field.
        TransactionException.TYPE_6_FIELD_WIDTH_EXCEEDED: (
            r"frame field too wide"
        ),
    }
