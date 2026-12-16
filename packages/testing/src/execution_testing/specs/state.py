"""Ethereum state test spec definition and filler."""

from dataclasses import replace
from pprint import pprint
from typing import (
    Any,
    Callable,
    ClassVar,
    Dict,
    Generator,
    List,
    Mapping,
    Optional,
    Sequence,
    Type,
)

import pytest
from pydantic import Field

from execution_testing.base_types import HexNumber
from execution_testing.client_clis import (
    Result,
    TransitionTool,
)
from execution_testing.exceptions import (
    BlockException,
    EngineAPIError,
    TransactionException,
)
from execution_testing.execution import (
    BaseExecute,
    ExecuteFormat,
    LabeledExecuteFormat,
    TransactionPost,
)
from execution_testing.fixtures import (
    FixtureFormat,
    LabeledFixtureFormat,
    StateFixture,
)
from execution_testing.fixtures.common import FixtureBlobSchedule
from execution_testing.fixtures.post_verifications import PostVerifications
from execution_testing.fixtures.state import (
    FixtureConfig,
    FixtureEnvironment,
    FixtureForkPost,
    FixtureTransaction,
    FixtureTransactionReceipt,
)
from execution_testing.forks import Fork, TransitionFork
from execution_testing.logging import (
    get_logger,
)
from execution_testing.test_types import (
    Alloc,
    BlockAccessListExpectation,
    Environment,
    PostStateContext,
    Transaction,
)
from execution_testing.test_types.balance_expectations import transaction_key
from execution_testing.test_types.chain_config_types import ChainConfigDefaults

from .base import BaseTest, FillResult, OpMode
from .blockchain import Block, BlockchainTest, Header
from .debugging import print_traces
from .frame_transaction_variant import (
    FRAME_TRANSACTION_VARIANT,
    convert_to_frame_transaction_variant,
    frame_transaction_variants,
)
from .helpers import RecordedPostStateContext, verify_transactions
from .invariants import BlockTotals, check_block_invariants

logger = get_logger(__name__)

BASE_STATE_TEST_FIXTURE_FORMATS: List[FixtureFormat | LabeledFixtureFormat] = [
    StateFixture,
    *(
        fixture_format.with_label_suffix(
            "from_state_test",
            f"A {fixture_format.format_id()} generated from a state_test",
        )
        for fixture_format in BlockchainTest.supported_fixture_formats
        # Exclude sync fixtures from state tests - they don't make sense
        # for state tests
        if "Sync" not in fixture_format.format_class().__name__
    ),
]
"""
Fixture formats a state test fills as authored, each of which also
fills as its ``frame_tx`` variant where eligible.
"""


def state_test_block_totals(
    *,
    fork: Fork,
    tx: Transaction,
    env: Environment,
    result: Result,
    context: PostStateContext,
) -> BlockTotals:
    """
    Return the totals of a state test's transaction, priced as its
    post-state is. A state test pays no reward and no withdrawals.
    """
    totals = BlockTotals(
        gas_limit=int(env.gas_limit),
        gas_used=int(result.gas_used),
        receipts_gas_used=0,
        base_fee_per_gas=0,
        blob_gas_used=0,
        blob_gas_price=0,
        issued=0,
    )
    if tx.error is not None:
        return totals
    receipt_gas = result.receipts[-1].cumulative_gas_used
    assert receipt_gas is not None, "receipt has no cumulative gas used"
    blob_gas_used = 0
    if tx.blob_versioned_hashes:
        blob_count = len(tx.blob_versioned_hashes)
        blob_gas_used = fork.blob_gas_per_blob() * blob_count
    landing = context.landing(transaction_key(tx))
    return replace(
        totals,
        receipts_gas_used=int(receipt_gas),
        base_fee_per_gas=landing.base_fee_per_gas(),
        blob_gas_used=blob_gas_used,
        blob_gas_price=landing.blob_gas_price() or 0,
    )


class StateTest(BaseTest):
    """
    Filler type that tests transactions over the period of a single block.
    """

    env: Environment = Field(default_factory=Environment)
    pre: Alloc
    post: Alloc
    tx: Transaction
    block_exception: (
        List[TransactionException | BlockException]
        | TransactionException
        | BlockException
        | None
    ) = None
    engine_api_error_code: Optional[EngineAPIError] = None
    blockchain_test_header_verify: Optional[Header] = None
    blockchain_test_rlp_modifier: Optional[Header] = None
    expected_block_access_list: Optional[BlockAccessListExpectation] = None
    chain_id: int = Field(
        default_factory=lambda: ChainConfigDefaults.chain_id,
        validate_default=True,
    )

    supported_fixture_formats: ClassVar[
        Sequence[FixtureFormat | LabeledFixtureFormat]
    ] = [
        *BASE_STATE_TEST_FIXTURE_FORMATS,
        *frame_transaction_variants(BASE_STATE_TEST_FIXTURE_FORMATS),
    ]
    supported_execute_formats: ClassVar[Sequence[LabeledExecuteFormat]] = [
        LabeledExecuteFormat(
            TransactionPost,
            "state_test",
            "An execute test derived from a state test",
        ),
    ]

    supported_markers: ClassVar[Dict[str, str]] = {
        "state_test_only": "Only generate a state test fixture",
        "frame_tx_incompatible": "The test's oracle depends on the "
        "transaction type, so no frame transaction variant is generated",
    }

    @classmethod
    def genesis_pre_allocation(
        cls,
        *,
        fork: Fork | TransitionFork,
        fixture_format: FixtureFormat | LabeledFixtureFormat,
    ) -> Mapping:
        """
        Return the fork's pre-allocation for a state fixture, and the
        blockchain pre-allocation for the blockchain fixtures derived from it.

        A state fixture cannot name a transition fork, so it allocates the
        accounts of the fork the transition starts from.
        """
        if fixture_format in BlockchainTest.supported_fixture_formats:
            return BlockchainTest.genesis_pre_allocation(
                fork=fork, fixture_format=fixture_format
            )
        return fork.transitions_from().pre_allocation()

    def post_state_context(
        self,
        *,
        tx: Transaction,
        env: Environment,
        fork: Fork,
        result: Result,
    ) -> PostStateContext:
        """Return the context in which the post-state is resolved."""
        context = RecordedPostStateContext()
        context.record_block(
            txs=[tx],
            fork=fork,
            base_fee_per_gas=(
                result.base_fee_per_gas
                if result.base_fee_per_gas is not None
                else env.base_fee_per_gas
            ),
            excess_blob_gas=(
                result.excess_blob_gas
                if result.excess_blob_gas is not None
                else env.excess_blob_gas
            ),
            fee_recipient=env.fee_recipient,
            # State tests apply no block reward.
            block_reward=0,
        )
        return context

    def verify_modified_gas_limit(
        self,
        *,
        t8n: TransitionTool,
        base_tool_result: Result,
        base_tool_alloc: Alloc,
        fork: Fork,
        current_gas_limit: int,
        pre_alloc: Alloc,
        env: Environment,
        ignore_gas_differences: bool,
    ) -> bool:
        """Verify a new lower gas limit yields the same transaction outcome."""
        base_traces = base_tool_result.traces
        assert base_traces is not None, (
            "Traces not collected for gas optimization"
        )
        new_tx = self.tx.copy(
            gas_limit=current_gas_limit
        ).with_signature_and_sender(fork=fork)
        modified_tool_output = t8n.evaluate(
            transition_tool_data=TransitionTool.TransitionToolData(
                alloc=pre_alloc,
                txs=[new_tx],
                env=env,
                fork=fork,
                chain_id=self.chain_id,
                reward=0,  # Reward on state tests is always zero
                blob_schedule=fork.blob_schedule(),
                state_test=True,
            ),
            slow_request=self.is_tx_gas_heavy_test,
        )
        modified_traces = modified_tool_output.result.traces
        assert modified_traces is not None, (
            "Traces not collected for gas optimization"
        )
        if not base_traces.are_equivalent(
            modified_tool_output.result.traces,
            ignore_gas_differences,
        ):
            logger.debug(
                f"Traces are not equivalent (gas_limit={current_gas_limit})"
            )
            return False
        modified_tool_alloc = modified_tool_output.alloc.materialize()
        try:
            self.post.verify_post_alloc(
                pre_alloc=pre_alloc,
                got_alloc=modified_tool_alloc,
                context=self.post_state_context(
                    tx=new_tx,
                    env=env,
                    fork=fork,
                    result=modified_tool_output.result,
                ),
            )
        except Exception as e:
            logger.debug(
                f"Post alloc is not equivalent (gas_limit={current_gas_limit})"
            )
            logger.debug(e)
            return False
        try:
            verify_transactions(
                txs=[new_tx],
                result=modified_tool_output.result,
                transition_tool_exceptions_reliable=t8n.exception_mapper.reliable,
            )
        except Exception as e:
            logger.debug(
                "Transactions are not equivalent "
                f"(gas_limit={current_gas_limit})"
            )
            logger.debug(e)
            return False
        if len(base_tool_alloc.root) != len(modified_tool_alloc.root):
            logger.debug(
                f"Post alloc is not equivalent (gas_limit={current_gas_limit})"
            )
            return False
        if base_tool_alloc.root.keys() != modified_tool_alloc.root.keys():
            logger.debug(
                f"Post alloc is not equivalent (gas_limit={current_gas_limit})"
            )
            return False
        for k in base_tool_alloc.root.keys():
            if k not in modified_tool_alloc:
                logger.debug(
                    "Post alloc is not equivalent "
                    f"(gas_limit={current_gas_limit})"
                )
                return False
            base_account = base_tool_alloc[k]
            modified_account = modified_tool_alloc[k]
            if (modified_account is None) != (base_account is None):
                logger.debug(
                    "Post alloc is not equivalent "
                    f"(gas_limit={current_gas_limit})"
                )
                return False
            if (
                modified_account is not None
                and base_account is not None
                and base_account.nonce != modified_account.nonce
            ):
                logger.debug(
                    "Post alloc is not equivalent "
                    f"(gas_limit={current_gas_limit})"
                )
                return False
        logger.debug(
            f"Gas limit is equivalent (gas_limit={current_gas_limit})"
        )
        return True

    @classmethod
    def discard_fixture_format_by_marks(
        cls,
        fixture_format: FixtureFormat | LabeledFixtureFormat,
        markers: List[pytest.Mark],
    ) -> bool:
        """
        Discard a fixture format from filling if the appropriate marker is
        used.
        """
        if "state_test_only" in [m.name for m in markers]:
            return fixture_format != StateFixture
        return False

    def _generate_blockchain_genesis_environment(self) -> Environment:
        """
        Generate the genesis environment for the BlockchainTest formatted test.
        """
        assert self.env.number >= 1, (
            "genesis block number cannot be negative, set state test "
            "env.number to at least 1"
        )
        assert self.env.timestamp >= 1, (
            "genesis timestamp cannot be negative, set state test "
            "env.timestamp to at least 1"
        )
        # There's only a handful of values that we need to set in the genesis
        # for the environment values at block 1 to make sense:
        # - Number: Needs to be N minus 1
        # - Timestamp: Needs to be zero, because the subsequent
        #              block can come at any time.
        # - Gas Limit: Changes from parent to child, needs to be set in genesis
        # - Base Fee Per Gas: Block's base fee depends on the parent's value
        # - Excess Blob Gas: Block's excess blob gas value depends on
        #                    the parent's value
        genesis_block_number = self.env.number - 1
        genesis_timestamp = 0
        genesis_fork = self.fork.fork_at(
            block_number=genesis_block_number, timestamp=genesis_timestamp
        )
        kwargs: Dict[str, Any] = {
            "number": genesis_block_number,
            "timestamp": genesis_timestamp,
        }

        if "gas_limit" in self.env.model_fields_set:
            kwargs["gas_limit"] = self.env.gas_limit

        if self.env.base_fee_per_gas:
            # Calculate genesis base fee per gas from state test's block#1 env
            kwargs["base_fee_per_gas"] = HexNumber(
                int(str(self.env.base_fee_per_gas), 0) * 8 // 7
            )

        if self.env.excess_blob_gas:
            genesis_base_fee_per_gas = (
                Environment(**kwargs)
                .set_fork_requirements(genesis_fork)
                .base_fee_per_gas
            )
            assert genesis_base_fee_per_gas is not None
            kwargs["excess_blob_gas"] = self._genesis_excess_blob_gas(
                excess_blob_gas=int(self.env.excess_blob_gas),
                genesis_base_fee_per_gas=int(genesis_base_fee_per_gas),
            )

        return Environment(**kwargs)

    def _genesis_excess_blob_gas(
        self, *, excess_blob_gas: int, genesis_base_fee_per_gas: int
    ) -> int:
        """
        Return the genesis excess blob gas from which the first block, which
        uses no blob gas, computes the state test's `excess_blob_gas`.

        That is usually one block's blob gas target more, taken from the
        first block's fork, which a transition fork can change from the
        genesis's. From EIP-7918 on, a parent base fee above the blob
        reserve price leaves the excess unchanged instead. Raise when no
        genesis can give that excess.
        """
        fork = self.fork.fork_at(
            block_number=self.env.number, timestamp=self.env.timestamp
        )
        calculator = fork.excess_blob_gas_calculator()
        target = fork.target_blobs_per_block() * fork.blob_gas_per_blob()
        for candidate in (excess_blob_gas + target, excess_blob_gas):
            child = calculator(
                parent_excess_blob_gas=candidate,
                parent_blob_gas_used=0,
                parent_base_fee_per_gas=genesis_base_fee_per_gas,
            )
            if child == excess_blob_gas:
                return candidate
        raise ValueError(
            f"no genesis gives block 1 an excess blob gas of "
            f"{excess_blob_gas} at base fee {genesis_base_fee_per_gas}: "
            "below one block's target the reserve price keeps the excess"
        )

    def _generate_blockchain_blocks(self) -> List[Block]:
        """
        Generate the single block that represents this state test in a
        BlockchainTest format.
        """
        number = self.env.number
        timestamp = self.env.timestamp
        fork = self.fork.fork_at(block_number=number, timestamp=timestamp)
        kwargs = {
            "number": self.env.number,
            "timestamp": self.env.timestamp,
            "prev_randao": self.env.prev_randao,
            "fee_recipient": self.env.fee_recipient,
            "gas_limit": self.env.gas_limit,
            "extra_data": self.env.extra_data,
            "withdrawals": self.env.withdrawals,
            "parent_beacon_block_root": self.env.parent_beacon_block_root,
            "slot_number": self.env.slot_number,
            "txs": [self.tx],
            "ommers": [],
            "header_verify": self.blockchain_test_header_verify,
            "rlp_modifier": self.blockchain_test_rlp_modifier,
            "expected_block_access_list": self.expected_block_access_list,
        }
        if not fork.header_prev_randao_required():
            kwargs["difficulty"] = self.env.difficulty
        if "block_exception" in self.model_fields_set:
            kwargs["exception"] = self.block_exception  # type: ignore
        elif "error" in self.tx.model_fields_set:
            kwargs["exception"] = self.tx.error  # type: ignore
        return [Block(**kwargs)]

    def generate_blockchain_test(self) -> BlockchainTest:
        """Generate a BlockchainTest fixture from this StateTest fixture."""
        # Checked before the genesis derivation below, which asks the
        # fork for blob constants a fork without blobs does not have.
        self.env.check_fork_fields(
            self.fork.fork_at(
                block_number=self.env.number, timestamp=self.env.timestamp
            )
        )
        blockchain_test = BlockchainTest.from_test(
            base_test=self,
            genesis_environment=self._generate_blockchain_genesis_environment(),
            pre=self.pre,
            post=self.post,
            blocks=self._generate_blockchain_blocks(),
        )
        return blockchain_test

    def make_state_test_fixture(
        self,
        t8n: TransitionTool,
    ) -> FillResult:
        """Create a fixture from the state test definition."""
        # We can't generate a state test fixture that names a transition fork,
        # so we get the fork at the block number and timestamp of the state
        # test
        fork = self.fork.fork_at(
            block_number=self.env.number, timestamp=self.env.timestamp
        )

        env = self.env.set_fork_requirements(fork)
        env.check_fork_fields(fork)
        tx = self.tx.with_gas_limit(
            max_gas_limit=env.gas_limit,
            transaction_gas_limit_cap=fork.transaction_gas_limit_cap(),
            state_gas_reservoir_enabled=fork.state_gas_reservoir_enabled(),
            transaction_total_gas_limit_cap=(
                fork.transaction_total_gas_limit_cap()
            ),
        ).with_signature_and_sender(keep_secret_key=True, fork=fork)
        pre_alloc = self.genesis_alloc(
            self.pre, fork=self.fork, fixture_format=StateFixture
        )
        if empty_accounts := pre_alloc.undeclared_empty_accounts():
            raise Exception(f"Empty accounts in pre state: {empty_accounts}")

        transition_tool_output = t8n.evaluate(
            transition_tool_data=TransitionTool.TransitionToolData(
                alloc=pre_alloc,
                txs=[tx],
                env=env,
                fork=fork,
                chain_id=self.chain_id,
                reward=0,  # Reward on state tests is always zero
                blob_schedule=fork.blob_schedule(),
                state_test=True,
            ),
            slow_request=self.is_tx_gas_heavy_test,
        )
        output_alloc = transition_tool_output.alloc.materialize()
        context = self.post_state_context(
            tx=tx, env=env, fork=fork, result=transition_tool_output.result
        )

        try:
            self.post.verify_post_alloc(
                pre_alloc=pre_alloc, got_alloc=output_alloc, context=context
            )
        except Exception as e:
            print_traces(t8n.get_traces())
            raise e

        try:
            verify_transactions(
                txs=[tx],
                result=transition_tool_output.result,
                transition_tool_exceptions_reliable=t8n.exception_mapper.reliable,
            )
        except Exception as e:
            print_traces(t8n.get_traces())
            pprint(transition_tool_output.result)
            pprint(output_alloc)
            raise e

        if self.invariant_checks:
            # A state test runs no block finalization, so it has no block
            # access list to check.
            check_block_invariants(
                fork=fork,
                pre_alloc=pre_alloc,
                post_alloc=output_alloc,
                result=transition_tool_output.result,
                txs=[tx],
                totals=state_test_block_totals(
                    fork=fork,
                    tx=tx,
                    env=env,
                    result=transition_tool_output.result,
                    context=context,
                ),
            )

        gas_optimization: int | None = None

        if (
            self.operation_mode == OpMode.OPTIMIZE_GAS
            or self.operation_mode == OpMode.OPTIMIZE_GAS_POST_PROCESSING
        ):
            ignore_gas_differences = (
                self.operation_mode == OpMode.OPTIMIZE_GAS_POST_PROCESSING
            )
            base_tool_output = transition_tool_output
            base_tool_alloc = base_tool_output.alloc.materialize()
            base_tool_result = base_tool_output.result

            assert base_tool_result.traces is not None, "Traces not found."

            # First try reducing the gas limit only by one, if the validation
            # fails, it means that the traces change even with the slightest
            # modification to the gas.
            tx_gas_limit = int(tx.gas_limit)

            if self.verify_modified_gas_limit(
                t8n=t8n,
                base_tool_result=base_tool_result,
                base_tool_alloc=base_tool_alloc,
                fork=fork,
                current_gas_limit=tx_gas_limit - 1,
                pre_alloc=pre_alloc,
                env=env,
                ignore_gas_differences=ignore_gas_differences,
            ):
                minimum_gas_limit = 0
                maximum_gas_limit = tx_gas_limit
                while minimum_gas_limit < maximum_gas_limit:
                    current_gas_limit = (
                        maximum_gas_limit + minimum_gas_limit
                    ) // 2
                    if self.verify_modified_gas_limit(
                        t8n=t8n,
                        base_tool_result=base_tool_result,
                        base_tool_alloc=base_tool_alloc,
                        fork=fork,
                        current_gas_limit=current_gas_limit,
                        pre_alloc=pre_alloc,
                        env=env,
                        ignore_gas_differences=ignore_gas_differences,
                    ):
                        maximum_gas_limit = current_gas_limit
                    else:
                        minimum_gas_limit = current_gas_limit + 1
                        if (
                            self.gas_optimization_max_gas_limit is not None
                            and minimum_gas_limit
                            > self.gas_optimization_max_gas_limit
                        ):
                            raise Exception(
                                "Requires more than the minimum "
                                f"{self.gas_optimization_max_gas_limit} "
                                "wanted."
                            )

                assert self.verify_modified_gas_limit(
                    t8n=t8n,
                    base_tool_result=base_tool_result,
                    base_tool_alloc=base_tool_alloc,
                    fork=fork,
                    current_gas_limit=minimum_gas_limit,
                    pre_alloc=pre_alloc,
                    env=env,
                    ignore_gas_differences=ignore_gas_differences,
                )
                gas_optimization = current_gas_limit
            else:
                raise Exception("Impossible to compare.")

        if len(transition_tool_output.result.receipts) == 1:
            receipt = FixtureTransactionReceipt.from_transaction_receipt(
                transition_tool_output.result.receipts[0], tx
            )
            receipt_root = FixtureTransactionReceipt.list_root([receipt])
            assert (
                transition_tool_output.result.receipts_root == receipt_root
            ), (
                f"Receipts root mismatch: "
                f"{transition_tool_output.result.receipts_root} != "
                f"{receipt_root.hex()}"
                f"Receipt: {receipt.rlp()}"
            )
        else:
            receipt = None

        fixture = StateFixture(
            env=FixtureEnvironment(**env.model_dump(exclude_none=True)),
            pre=pre_alloc,
            post={
                fork: [
                    FixtureForkPost(
                        state_root=transition_tool_output.result.state_root,
                        logs_hash=transition_tool_output.result.logs_hash,
                        receipt=receipt,
                        tx_bytes=tx.rlp(),
                        expect_exception=tx.error,
                        state=output_alloc,
                    )
                ]
            },
            transaction=FixtureTransaction.from_transaction(tx),
            config=FixtureConfig(
                blob_schedule=FixtureBlobSchedule.from_blob_schedule(
                    fork.blob_schedule()
                ),
                chain_id=self.chain_id,
            ),
        )
        return FillResult(
            fixture=fixture,
            gas_optimization=gas_optimization,
            benchmark_gas_used=transition_tool_output.result.gas_used,
            benchmark_opcode_count=transition_tool_output.result.opcode_count,
            post_verifications=PostVerifications.from_alloc(self.post),
        )

    def get_genesis_environment(self) -> Environment:
        """Get the genesis environment for pre-allocation groups."""
        return self.generate_blockchain_test().get_genesis_environment()

    def generate(
        self,
        t8n: TransitionTool,
        fixture_format: FixtureFormat | LabeledFixtureFormat,
    ) -> FillResult:
        """Generate the BlockchainTest fixture."""
        self.check_exception_test(exception=self.tx.error is not None)
        test = self
        if isinstance(
            fixture_format, LabeledFixtureFormat
        ) and fixture_format.is_variant(FRAME_TRANSACTION_VARIANT):
            test = convert_to_frame_transaction_variant(self)
        if fixture_format in BlockchainTest.supported_fixture_formats:
            return test.generate_blockchain_test().generate(
                t8n=t8n, fixture_format=fixture_format
            )
        elif fixture_format == StateFixture:
            return test.make_state_test_fixture(t8n)

        raise Exception(f"Unknown fixture format: {fixture_format}")

    def execute(
        self,
        *,
        execute_format: ExecuteFormat | LabeledExecuteFormat,
    ) -> BaseExecute:
        """Generate the list of test fixtures."""
        if execute_format == TransactionPost:
            # Pass gas validation params for benchmark tests
            # If not benchmark mode, skip gas used validation
            if self.operation_mode != OpMode.BENCHMARKING:
                self.skip_gas_used_validation = True
            benchmark_mode = self.operation_mode == OpMode.BENCHMARKING
            return TransactionPost(
                blocks=[[self.tx]],
                post=self.post,
                benchmark_mode=benchmark_mode,
                expected_block_access_list=self.expected_block_access_list,
            )
        raise Exception(f"Unsupported execute format: {execute_format}")


StateTestSpec = Callable[[str], Generator[StateTest, None, None]]
StateTestFiller = Type[StateTest]
