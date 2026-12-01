"""
Create a transition tool for the given fork.

The ``T8N`` class consumes testing-package pydantic types directly; the
JSON CLI surface lives in :mod:`.cli`.
"""

from contextlib import AbstractContextManager
from typing import (
    TYPE_CHECKING,
    Any,
    Dict,
    Final,
    List,
    Optional,
    Sequence,
    Tuple,
    Type,
    TypeVar,
)

from ethereum import trace
from ethereum.exceptions import EthereumException, InvalidBlock
from ethereum.fork_criteria import ByBlockNumber, ByTimestamp, Unscheduled
from ethereum.merkle_patricia_trie import trie_set
from ethereum_rlp import rlp
from ethereum_spec_tools.forks import (
    ForkOverrides,
    Hardfork,
    TemporaryHardfork,
)
from ethereum_spec_tools.loaders.fixture_loader import Load
from ethereum_spec_tools.loaders.transaction_loader import (
    TransactionLoad,
    UnsupportedTxError,
)
from ethereum_spec_tools.utils import get_stream_logger, resolve_fork
from ethereum_types.bytes import Bytes, Bytes20, Bytes32
from ethereum_types.numeric import U64, U256, Uint
from typing_extensions import override

from .block_environment import Ommer, build_block_environment
from .evm_trace.group import GroupTracer
from .result import build_result, record_rejected_tx

if TYPE_CHECKING:
    from execution_testing.client_clis.cli_types import (
        TransitionToolOutput,
    )
    from execution_testing.client_clis.transition_tool import (
        TransitionTool,
    )
    from execution_testing.exceptions import ExceptionMapper
    from execution_testing.forks import Fork, TransitionFork
    from execution_testing.test_types import (
        Environment as TestingEnvironment,
    )
    from execution_testing.test_types import (
        Transaction as TestingTransaction,
    )

    TransitionToolData = TransitionTool.TransitionToolData

T = TypeVar("T")


class ForkCache(AbstractContextManager):
    """
    Stores references to temporary hardforks and cleans them up when exited.
    """

    _cache: Final[dict[tuple[str, ForkOverrides], TemporaryHardfork]]

    def __init__(self) -> None:
        self._cache = {}

    @override
    def __exit__(self, *args: object, **kwargs: object) -> None:
        for fork in self._cache.values():
            fork.__exit__(*args, **kwargs)
        self._cache.clear()

    def get(
        self,
        template: Hardfork,
        fork_criteria: ByBlockNumber | ByTimestamp | Unscheduled | None = None,
        blob_target_gas_per_block: U64 | None = None,
        gas_per_blob: U64 | None = None,
        blob_min_gasprice: Uint | None = None,
        blob_base_fee_update_fraction: Uint | None = None,
        max_blob_gas_per_block: U64 | None = None,
        blob_schedule_target: U64 | None = None,
        blob_schedule_max: U64 | None = None,
    ) -> Hardfork:
        """
        Search the cache for a matching hardfork, or create one if it doesn't
        exist.
        """
        overrides = ForkOverrides(
            fork_criteria=fork_criteria,
            blob_target_gas_per_block=blob_target_gas_per_block,
            gas_per_blob=gas_per_blob,
            blob_min_gasprice=blob_min_gasprice,
            blob_base_fee_update_fraction=blob_base_fee_update_fraction,
            max_blob_gas_per_block=max_blob_gas_per_block,
            blob_schedule_target=blob_schedule_target,
            blob_schedule_max=blob_schedule_max,
        )
        if overrides.matches_template(template):
            return template

        cache_key = (template.short_name, overrides)
        try:
            return self._cache[cache_key]
        except KeyError:
            pass

        clone = Hardfork.clone(template=template, overrides=overrides)
        self._cache[cache_key] = clone
        return clone


class T8N(Load):
    """
    Execute the transition function on already-parsed inputs.

    ``T8N`` is JSON-free: callers hand in a testing
    ``TransitionTool.TransitionToolData`` (alloc / env / txs /
    blob_schedule / fork / chain_id / reward / state_test) plus any
    pre-PoS ommer data, and ``run()`` returns a
    :class:`~execution_testing.client_clis.cli_types.TransitionToolOutput`.
    See :mod:`.cli` for the JSON wrapper used by the
    ``ethereum-spec-evm t8n`` entry point.
    """

    tracers: Final[GroupTracer | None]
    alloc: Any
    env: "TestingEnvironment"
    txs: List["TestingTransaction"]
    included_txs: List[Any]
    ommers: List[Ommer]
    rejected_transactions: List[Any]
    body: Bytes
    state_test: bool
    state_reward: int
    fork_schedule: "Fork | TransitionFork"
    zero_nonce_storage_accounts: Tuple[Bytes20, ...]
    exception_mapper: Optional["ExceptionMapper"]
    inclusion_list_txs: Optional[List["TestingTransaction"]]
    _block_exception: Optional[str]

    def __init__(
        self,
        t8n_data: "TransitionToolData",
        *,
        cache: ForkCache,
        fork_block: Optional[int] = None,
        ommers: Sequence[Ommer] = (),
        tracers: Optional[GroupTracer] = None,
        exception_mapper: Optional["ExceptionMapper"] = None,
    ) -> None:
        # ``t8n_data.fork`` may be a transition fork: resolve the spec
        # module from the side of the boundary this block falls on, and
        # keep the schedule so ``is_fork_block`` can tell the first block
        # of the target fork from the later ones. Legacy CLI aliases such
        # as ``HomesteadToDaoAt5`` are unfolded by ``find_fork`` in
        # :mod:`.cli`, which reports the activation block number via
        # ``fork_block`` instead.
        active_fork = t8n_data.active_fork
        fork_module = resolve_fork(active_fork.transition_tool_name())
        fork_criteria: Optional[ByBlockNumber] = None
        if fork_block is not None and fork_block != 0:
            fork_criteria = ByBlockNumber(fork_block)

        # Translate ``t8n_data.blob_params`` (testing ``ForkBlobSchedule``)
        # into the override arguments ``ForkCache.get`` consumes.
        #
        # Only forward overrides for BPO forks. BPO forks share their
        # non-BPO ancestor's spec module and rely on the override to
        # differentiate their blob schedule. Non-BPO forks (Cancun,
        # Prague, Amsterdam, …) carry the correct schedule built into
        # their spec module — overriding here would force ``ForkCache``
        # to clone the fork into a temporary directory whenever the
        # override values don't byte-match the constants, attributing
        # all opcode coverage to the clone's ``/tmp/...`` paths instead
        # of the original ``src/ethereum/forks/<fork>/`` source.
        target_blobs_per_block: Optional[U64] = None
        max_blobs_per_block: Optional[U64] = None
        base_fee_update_fraction: Optional[Uint] = None
        if (
            t8n_data.blob_params is not None
            and active_fork.bpo_fork()
            and active_fork != active_fork.non_bpo_ancestor()
        ):
            target_blobs_per_block = U64(
                int(t8n_data.blob_params.target_blobs_per_block)
            )
            max_blobs_per_block = U64(
                int(t8n_data.blob_params.max_blobs_per_block)
            )
            base_fee_update_fraction = Uint(
                int(t8n_data.blob_params.base_fee_update_fraction)
            )

        fork = cache.get(
            fork_module,
            fork_criteria,
            blob_schedule_target=target_blobs_per_block,
            blob_schedule_max=max_blobs_per_block,
            blob_base_fee_update_fraction=base_fee_update_fraction,
        )

        # The tracer active before this transition, put back by `run`.
        self._previous_tracer: trace.EvmTracer | None = None
        if tracers is not None:
            if len(tracers.tracers) == 1:
                # A group of one would add a call to every trace event.
                (tracer,) = tracers.tracers
                self._previous_tracer = trace.set_evm_trace(tracer)
            else:
                self._previous_tracer = trace.set_evm_trace(tracers)
        self.tracers = tracers

        self.logger = get_stream_logger("T8N")
        super().__init__(fork)

        self.chain_id = U64(t8n_data.chain_id)
        self.state_test = t8n_data.state_test
        self.state_reward = t8n_data.reward
        self.fork_schedule = t8n_data.fork
        self.zero_nonce_storage_accounts = tuple(
            Bytes20(address)
            for address in t8n_data.zero_nonce_storage_accounts
        )
        self.exception_mapper = exception_mapper

        from execution_testing.client_clis.cli_types import LazyAlloc

        # Copy the input alloc so `apply_diff` never changes the caller's
        # object: the copy has its own account map, and `apply_diff`
        # replaces accounts in it instead of mutating the ones it shares
        # with the input. Without this, multi-block tests that contain an
        # invalid block would observe a mutated pre-state, while the
        # testing framework expects `previous_alloc` to remain unchanged
        # when `block.exception` is set.
        input_alloc = t8n_data.alloc
        if isinstance(input_alloc, LazyAlloc):
            input_alloc = input_alloc.materialize()
        self.alloc = input_alloc.structural_copy()
        self.alloc.migrate_state_commitment(active_fork.state_commitment())
        self.env = t8n_data.env
        self.txs = list(t8n_data.txs)
        self.included_txs = []
        self.ommers = list(ommers)
        self.body = Bytes()
        self.rejected_transactions = []
        self.inclusion_list_txs = (
            list(t8n_data.inclusion_list_txs)
            if t8n_data.inclusion_list_txs is not None
            else None
        )
        self.inclusion_list_satisfied: bool | None = None
        self.inclusion_list_inputs: Any = None
        self.inclusion_list_snapshots: Dict[Uint, Any] = {}
        self.inclusion_list_snapshot_indices: set[Uint] = set()
        if self.fork.has_omission_claims and not self.state_test:
            if t8n_data.inclusion_lists is None:
                raise ValueError("Separate inclusion lists must be supplied")
            self.inclusion_list_txs = [
                tx
                for inclusion_list in t8n_data.inclusion_lists
                for tx in inclusion_list
            ]
            self.inclusion_list_inputs = self.fork.InclusionListInputs(
                inclusion_lists=tuple(
                    tuple(Bytes(tx.rlp()) for tx in inclusion_list)
                    for inclusion_list in t8n_data.inclusion_lists
                ),
                claims=tuple(
                    self.fork.OmissionClaim(
                        transaction_hash=Bytes32(claim.transaction_hash),
                        evaluation_index=U64(claim.evaluation_index),
                    )
                    for claim in t8n_data.omission_claims or []
                ),
            )
            self.fork.validate_inclusion_list_inputs(
                self.inclusion_list_inputs
            )
            self.inclusion_list_snapshot_indices = self.fork.snapshot_indices(
                self.inclusion_list_inputs,
                Uint(len(self.txs)),
                tuple(Bytes(tx.rlp()) for tx in self.txs),
            )

    def _tracer(self, type_: Type[T]) -> T:
        group = self.tracers
        if group is None:
            raise Exception("no tracer configured")
        found = next((x for x in group.tracers if isinstance(x, type_)), None)
        if found is None:
            raise Exception(f"no tracer of type `{type_}` found")
        return found

    def block_environment(self) -> Any:
        """
        Build the fork's ``BlockEnvironment`` for the current block.

        Side effect: stores the resulting ``BlockState`` on ``self`` so
        ``extract_block_diff`` can be called after execution.
        """
        block_env = build_block_environment(
            fork=self.fork,
            env=self.env,
            pre_state=self.alloc,
            chain_id=self.chain_id,
            state_test=self.state_test,
        )
        self._block_state = block_env.state
        return block_env

    def convert_transaction(self, tx: "TestingTransaction") -> Any:
        """
        Convert a testing ``Transaction`` into the fork's tx object.

        TODO: Replace with ``self.fork.decode_transaction(tx.rlp())``
        once two pieces land in a follow-up PR:

        1. Pre-Berlin forks gain a ``decode_transaction``. Pre-Berlin forks
           predate typed txs and currently expose no decode entry
           point — block decoding produces the legacy class directly.
        2. The testing exception_mapper learns to surface
           ``DecodingError`` (raised when a contract-creating typed tx
           like ``BlobTransaction`` (``to=None``) reaches
           ``decode_transaction``) as the canonical
           ``TransactionTypeContractCreationError``. Today
           ``TransactionLoad`` constructs the tx object even when its
           shape is illegal for the fork, so ``check_transaction``
           inside ``process_transaction`` raises the canonical error.

        Until both are in place, we go through ``TransactionLoad``
        (the JSON loader) which handles both concerns.
        """
        raw: Dict[str, Any] = tx.model_dump(
            mode="json", by_alias=True, exclude_none=True
        )
        # Bridge testing-side aliases (geth-compatible) to the names
        # ``TransactionLoad`` expects.
        if "input" in raw:
            raw.setdefault("data", raw["input"])
        if "gas" in raw:
            raw.setdefault("gasLimit", raw["gas"])
        # ``to == None`` is dumped as JSON ``null``; ``TransactionLoad``
        # treats the empty string as the contract-creation sentinel.
        if raw.get("to") in (None, "0x"):
            raw["to"] = ""
        # Ensure the ``type`` field is set so ``TransactionLoad``
        # dispatches to the right tx class (testing's dump uses ``ty``
        # which serializes to ``type`` only on some fork variants).
        raw.setdefault("type", "0x" + format(int(tx.ty), "02x"))
        return TransactionLoad(raw, self.fork).read()

    def _encode_representable(
        self, txs: Sequence["TestingTransaction"]
    ) -> tuple[Any, ...]:
        """
        Encode the transactions the fork can represent.

        Skip those ``convert_transaction`` rejects as malformed: no valid
        block carries them and the fork cannot decode them from a list.
        """
        encoded = []
        for tx in txs:
            try:
                fork_tx = self.convert_transaction(tx)
            except UnsupportedTxError:
                continue
            encoded.append(self.fork.encode_transaction(fork_tx))
        return tuple(encoded)

    def pay_block_rewards(self, block_reward: U256, block_env: Any) -> None:
        """Apply the block rewards to the block coinbase."""
        ommer_count = U256(len(self.ommers))
        miner_reward = block_reward + (
            ommer_count * (block_reward // U256(32))
        )

        rewards_state = self.fork.TransactionState(parent=block_env.state)

        self.fork.create_ether(rewards_state, block_env.coinbase, miner_reward)

        for ommer in self.ommers:
            # ``delta`` is the age of the ommer relative to the current block.
            ommer_age = U256(int(ommer.delta, 16))
            ommer_miner_reward = (
                (U256(8) - ommer_age) * block_reward
            ) // U256(8)
            self.fork.create_ether(
                rewards_state, ommer.address, ommer_miner_reward
            )

        self.fork.incorporate_tx_into_block(rewards_state)

    def _capture_inclusion_list_state(
        self, block_env: Any, block_output: Any, index: Uint
    ) -> None:
        """Save a replay point only when the supplied claims need it."""
        if index in self.inclusion_list_snapshot_indices:
            self.inclusion_list_snapshots[index] = (
                self.fork.capture_inclusion_list_state(block_env, block_output)
            )

    def _process_txs(self, block_env: Any, block_output: Any) -> None:
        """
        Execute every transaction in ``self.txs`` against ``block_env``.

        Rejected transactions are skipped. They are reported under their
        position in the input, but they leave no trace in the block: the
        transactions that follow take the position the rejected one would
        have had, as if it had never been supplied. Accepted transactions
        are added to ``self.included_txs``, so its length is the index the
        next one takes.
        """
        for tx_index, testing_tx in enumerate(self.txs):
            try:
                fork_tx = self.convert_transaction(testing_tx)
                self.fork.process_transaction(
                    block_env,
                    block_output,
                    fork_tx,
                    Uint(len(self.included_txs)),
                )
                self._capture_inclusion_list_state(
                    block_env, block_output, Uint(tx_index + 1)
                )
            except (EthereumException, UnsupportedTxError) as e:
                # `UnsupportedTxError` covers ``convert_transaction``
                # failures when a typed tx is structurally malformed for
                # this fork (e.g. a contract-creating BlobTransaction).
                #
                # ``process_transaction`` adds the transaction to the
                # transactions trie before it checks it is admissible, so
                # take it out again. An error after that point, which
                # would also have added a receipt, cannot happen: the
                # fork raises only while admitting the transaction.
                trie_set(
                    block_output.transactions_trie,
                    rlp.encode(Uint(len(self.included_txs))),
                    None,
                )
                record_rejected_tx(self, tx_index, e)
                self.logger.warning(f"Transaction {tx_index} failed: {e!r}")
            else:
                self.included_txs.append(fork_tx)

    def run_state_test(self) -> None:
        """
        Apply a single transaction on pre-state. No system operations
        are performed.
        """
        self._block_env = self.block_environment()
        self._block_output = self.fork.BlockOutput()

        if len(self.txs) > 0:
            testing_tx = self.txs[0]
            try:
                fork_tx = self.convert_transaction(testing_tx)
                self.fork.process_transaction(
                    block_env=self._block_env,
                    block_output=self._block_output,
                    tx=fork_tx,
                    index=Uint(0),
                )
            except (EthereumException, UnsupportedTxError) as e:
                trie_set(
                    self._block_output.transactions_trie,
                    rlp.encode(Uint(0)),
                    None,
                )
                record_rejected_tx(self, 0, e)
                self.logger.warning(f"Transaction 0 failed: {e!r}")
            else:
                self.included_txs.append(fork_tx)

        self._block_exception = None
        self.result = build_result(
            self,
            self._block_env,
            self._block_output,
            self._block_exception,
            self.rejected_transactions,
        )

    @property
    def is_fork_block(self) -> bool:
        """
        Check whether this block is the first block of its fork.

        Mirror the spec's ``is_fork_block`` with the testing fork
        schedule: the block falls on a different side of the transition
        than its parent. A plain fork has no boundary, so a chain that
        starts inside the fork has no fork block.
        """
        if self.env.number == 0 or self.env.parent_timestamp is None:
            return False
        parent_fork = self.fork_schedule.fork_at(
            block_number=int(self.env.number) - 1,
            timestamp=int(self.env.parent_timestamp),
        )
        return parent_fork != self.fork_schedule.fork_at(
            block_number=int(self.env.number),
            timestamp=int(self.env.timestamp),
        )

    def _run_blockchain_test(self, block_env: Any, block_output: Any) -> None:
        # EIP-8253: the fork block bumps the nonce of the zero-nonce
        # storage accounts before any pre-execution system call.
        if self.fork.has_zero_nonce_storage_accounts and self.is_fork_block:
            self.fork.bump_zero_nonce_storage_accounts(
                block_env, self.zero_nonce_storage_accounts
            )

        # Same order as the fork's `apply_body`: beacon roots, then history.
        if self.fork.has_beacon_roots_address:
            self.fork.process_unchecked_system_transaction(
                block_env=block_env,
                target_address=self.fork.BEACON_ROOTS_ADDRESS,
                data=block_env.parent_beacon_block_root,
            )

        if self.fork.has_compute_requests_hash:
            self.fork.process_unchecked_system_transaction(
                block_env=block_env,
                target_address=self.fork.HISTORY_STORAGE_ADDRESS,
                data=block_env.block_hashes[-1],  # The parent hash
            )

        self._capture_inclusion_list_state(block_env, block_output, Uint(0))
        self._process_txs(block_env, block_output)

        if not self.fork.has_omission_claims:
            # Report a verdict only when the check runs, never a default;
            # `BlockchainTest` fails the fill when a fork with lists gets none.
            if self.fork.has_inclusion_list_satisfied:
                if self.inclusion_list_txs is None:
                    raise Exception(
                        f"the `{self.fork.hardfork.short_name}` fork spec "
                        "tracks `inclusion_list_satisfied`, so inclusion list "
                        "transactions are required; a block without an "
                        "inclusion list must pass an empty one"
                    )
                self.inclusion_list_satisfied = (
                    self.fork.check_inclusion_list_transactions(
                        block_env,
                        block_output,
                        self._encode_representable(self.txs),
                        self._encode_representable(self.inclusion_list_txs),
                    )
                )

        # EIP-7928: Post-execution operations use index N+1
        if self.fork.has_hash_block_access_list:
            block_env.block_access_list_builder.block_access_index = (
                self.fork.BlockAccessIndex(
                    Uint(len(self.included_txs)) + Uint(1)
                )
            )

        if not self.fork.proof_of_stake and self.state_reward != -1:
            # ``-1`` is the sentinel for "skip block rewards entirely"
            # (testing-side ``TransitionToolData.__post_init__`` sets
            # this for genesis blocks; the CLI wrapper resolves a
            # ``--state.reward=None`` to the fork's ``BLOCK_REWARD``
            # before constructing the data).
            self.pay_block_rewards(U256(self.state_reward), block_env)

        if self.fork.has_withdrawal:
            withdrawals = self.env.withdrawals or []
            fork_withdrawals = tuple(
                self.fork.Withdrawal(
                    U64(int(w.index)),
                    U64(int(w.validator_index)),
                    self.fork.hex_to_address(w.address.hex()),
                    U64(int(w.amount)),
                )
                for w in withdrawals
            )
            self.fork.process_withdrawals(
                block_env, block_output, fork_withdrawals
            )

        if self.fork.has_compute_requests_hash:
            self.fork.process_general_purpose_requests(block_env, block_output)

        if self.fork.has_hash_block_access_list:
            block_output.block_access_list = self.fork.build_block_access_list(
                block_env.block_access_list_builder, block_env.state
            )

            # Validate block access list gas limit constraint (EIP-7928)
            self.fork.validate_block_access_list_gas_limit(
                block_access_list=block_output.block_access_list,
                block_gas_limit=block_env.block_gas_limit,
            )

        # Replay must not change block validity or contaminate block outputs.
        # Capture points precede post-execution operations; evaluate only
        # after those operations and block-level constraints have succeeded.
        if self.fork.has_omission_claims:
            if not self.rejected_transactions:
                self.inclusion_list_satisfied = self.fork.check_inclusion_list(
                    block_env,
                    tuple(Bytes(tx.rlp()) for tx in self.txs),
                    self.inclusion_list_inputs,
                    self.inclusion_list_snapshots,
                    block_output,
                )

    def run_blockchain_test(self) -> None:
        """
        Apply a block on the pre-state. Also includes system operations.
        """
        self._block_env = self.block_environment()
        self._block_output = self.fork.BlockOutput()
        self._block_exception = None

        try:
            self._run_blockchain_test(self._block_env, self._block_output)
        except InvalidBlock as e:
            self._block_exception = f"{e}"
            if self.fork.has_hash_block_access_list:
                # Build the access list from what ran before the failure.
                # Left empty, the header would commit to a wrong list, a
                # second defect next to the one the test expects.
                self._block_output.block_access_list = (
                    self.fork.build_block_access_list(
                        self._block_env.block_access_list_builder,
                        self._block_env.state,
                    )
                )

        self.result = build_result(
            self,
            self._block_env,
            self._block_output,
            self._block_exception,
            self.rejected_transactions,
        )

    def run(self) -> "TransitionToolOutput":
        """
        Execute the transition; return the in-memory result.

        The returned ``TransitionToolOutput`` carries the post-state
        ``Alloc`` as a ``MaterializedAlloc`` (already in memory, so
        ``get()`` is a no-op), the ``Result`` (state root, receipts,
        rejected txs, block exception, …), and the encoded transaction
        body as raw RLP bytes. The JSON CLI surface lives in
        :func:`.cli.write_t8n_outputs`.
        """
        from execution_testing.base_types import Bytes as TestingBytes
        from execution_testing.client_clis.cli_types import (
            MaterializedAlloc,
            TransitionToolOutput,
        )

        try:
            if self.state_test:
                self.run_state_test()
            else:
                self.run_blockchain_test()
        finally:
            if self._previous_tracer is not None:
                trace.set_evm_trace(self._previous_tracer)
                self._previous_tracer = None

        self.body = Bytes(
            rlp.encode(
                [self.fork.encode_transaction(tx) for tx in self.included_txs]
            )
        )

        # Apply the block diff in place so `self.alloc` is the post-state
        # when the caller reads it. Safe to do unconditionally, as
        # `self.alloc` is a structural copy taken in `__init__`, so the
        # diff never reaches the caller.
        diff = self.fork.extract_block_diff(self._block_state)
        self.alloc.apply_diff(diff)

        return TransitionToolOutput(
            alloc=MaterializedAlloc(
                alloc=self.alloc,
                _state_root=self.result.state_root,
            ),
            result=self.result,
            body=TestingBytes(self.body),
        )
