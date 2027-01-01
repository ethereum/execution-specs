"""Ethereum benchmark test spec definition and filler."""

import math
from abc import ABC, abstractmethod
from collections import Counter
from dataclasses import dataclass, field
from typing import (
    Any,
    Callable,
    ClassVar,
    Dict,
    Generator,
    Iterable,
    List,
    Mapping,
    Sequence,
    Type,
)

import pytest
from pydantic import ConfigDict, Field

from execution_testing.base_types import Address, HexNumber
from execution_testing.client_clis import TransitionTool
from execution_testing.client_clis.cli_types import OpcodeCount
from execution_testing.execution import (
    BaseExecute,
    ExecuteFormat,
    LabeledExecuteFormat,
    TransactionPost,
)
from execution_testing.fixtures import (
    BlockchainEngineFixture,
    BlockchainEngineStatefulFixture,
    BlockchainEngineXFixture,
    BlockchainFixture,
    FixtureFormat,
    LabeledFixtureFormat,
)
from execution_testing.forks import Fork, TransitionFork
from execution_testing.test_types import Alloc, Environment, Transaction
from execution_testing.vm import Bytecode, Op

from .base import BaseTest, FillResult
from .blockchain import (
    Block,
    BlockchainTest,
)


@dataclass(frozen=True)
class OpcodeTarget:
    """
    Map a display name to an underlying opcode for count validation.

    Use when the fixture metadata should show a descriptive label (e.g. a
    precompile name) while opcode-count validation targets the real EVM
    opcode that gets executed (e.g. STATICCALL).
    """

    name: str
    opcode: Op

    def __str__(self) -> str:
        """Return the display name."""
        return self.name


def _concatenate(blocks: Sequence[Bytecode]) -> Bytecode:
    """
    Concatenate the blocks pairwise, so each byte is copied O(log n) times
    instead of O(n) times by a running sum.
    """
    merged = list(blocks)
    while len(merged) > 1:
        merged = [
            merged[i] + merged[i + 1] if i + 1 < len(merged) else merged[i]
            for i in range(0, len(merged), 2)
        ]
    return merged[0]


@dataclass(kw_only=True)
class BenchmarkCodeGenerator(ABC):
    """Abstract base class for generating benchmark bytecode."""

    setup: Bytecode = field(default_factory=Bytecode)
    cleanup: Bytecode = field(default_factory=Bytecode)
    tx_kwargs: Dict[str, Any] = field(default_factory=dict)
    code_padding_opcode: Op | None = None
    _contract_address: Address | None = None

    @abstractmethod
    def deploy_contracts(self, *, pre: Alloc, fork: Fork) -> Address:
        """Deploy any contracts needed for the benchmark."""
        ...

    def generate_transaction(
        self, *, pre: Alloc, gas_benchmark_value: int
    ) -> Transaction:
        """Generate transaction that executes the looping contract."""
        assert self._contract_address is not None
        if "gas_limit" not in self.tx_kwargs:
            self.tx_kwargs["gas_limit"] = gas_benchmark_value

        return Transaction(
            to=self._contract_address,
            sender=pre.fund_eoa(),
            **self.tx_kwargs,
        )

    def generate_repeated_code(
        self,
        *,
        repeated_code: Bytecode | Iterable[Bytecode],
        setup: Bytecode | None = None,
        cleanup: Bytecode | None = None,
        fork: Fork,
    ) -> Bytecode:
        """
        Build the loop code: the setup, as many attack blocks as fit in the
        code size limit, the cleanup and the jump back.

        `repeated_code` is either one block, repeated, or an iterable of
        blocks, taken in order until the next one does not fit or they run
        out.
        """
        max_code_size = fork.max_code_size()
        if setup is None:
            setup = Bytecode()
        if cleanup is None:
            cleanup = Bytecode()
        overhead = (
            len(setup)
            + len(Op.JUMPDEST)
            + len(cleanup)
            + len(Op.JUMP(len(setup)))
        )
        available_space = max_code_size - overhead
        if isinstance(repeated_code, Bytecode):
            assert len(repeated_code) > 0, "repeated_code cannot be empty"
            body = repeated_code * (available_space // len(repeated_code))
        else:
            blocks: List[Bytecode] = []
            for block in repeated_code:
                assert len(block) > 0, "repeated_code blocks cannot be empty"
                available_space -= len(block)
                if available_space < 0:
                    break
                blocks.append(block)
            assert blocks, "no block of repeated_code fits"
            body = _concatenate(blocks)

        # TODO: Unify the PUSH0 and PUSH1 usage.
        code = setup + Op.JUMPDEST + body
        code += cleanup + (
            Op.JUMP(len(setup)) if len(setup) > 0 else Op.PUSH0 + Op.JUMP
        )
        # Pad the code to the maximum code size.
        if self.code_padding_opcode is not None:
            padding_size = max_code_size - len(code) - 1
            if padding_size > 0:
                code += Op.STOP + self.code_padding_opcode * padding_size
        self._validate_code_size(code, fork)

        return code

    def _validate_code_size(self, code: Bytecode, fork: Fork) -> None:
        """Validate that the generated code fits within size limits."""
        if len(code) > fork.max_code_size():
            raise ValueError(
                f"Generated code size {len(code)} exceeds maximum "
                f"allowed size {fork.max_code_size()}"
            )


class BenchmarkTest(BaseTest):
    """Test type designed specifically for benchmark test cases."""

    model_config = ConfigDict(extra="forbid")

    pre: Alloc = Field(default_factory=Alloc)
    post: Alloc = Field(default_factory=Alloc)
    tx: Transaction | Callable[[], Transaction] | None = None
    # The payer of the frame transaction `tx`, the sender by default, or a
    # callable returning the payer of each copy.
    payer: Callable[[Transaction], Address] | Address | None = Field(
        default=None, union_mode="left_to_right"
    )
    setup_blocks: List[Block] = Field(default_factory=list)
    blocks: List[Block] | None = None
    env: Environment = Field(default_factory=Environment)
    expected_benchmark_gas_used: int | None = None
    gas_benchmark_value: int = Field(
        default_factory=lambda: int(Environment().gas_limit)
    )
    expected_opcode_count: int | None = None
    target_opcode: Op | OpcodeTarget | None = None
    code_generator: BenchmarkCodeGenerator | None = None
    # By default, benchmark tests require neither of these
    include_full_post_state_in_output: bool = False
    include_tx_receipts_in_output: bool = False

    supported_fixture_formats: ClassVar[
        Sequence[FixtureFormat | LabeledFixtureFormat]
    ] = [
        BlockchainFixture,
        BlockchainEngineFixture,
        BlockchainEngineXFixture,
        BlockchainEngineStatefulFixture,
    ]

    supported_execute_formats: ClassVar[Sequence[LabeledExecuteFormat]] = [
        LabeledExecuteFormat(
            TransactionPost,
            "benchmark_test",
            "An execute test derived from a benchmark test",
        ),
    ]

    supported_markers: ClassVar[Dict[str, str]] = {
        "blockchain_test_engine_only": (
            "Only generate blockchain test engine fixtures"
        ),
        "blockchain_test_only": "Only generate a blockchain test fixture",
        "repricing": "Mark test as reference test for gas repricing analysis",
    }

    def model_post_init(self, __context: Any, /) -> None:
        """
        Model post-init to assert that the custom pre-allocation was
        provided and the default was not used.
        """
        super().model_post_init(__context)
        assert "pre" in self.model_fields_set, (
            "pre allocation was not provided"
        )

        set_props = [
            name
            for name, val in [
                ("code_generator", self.code_generator),
                ("blocks", self.blocks),
                ("tx", self.tx),
            ]
            if val is not None
        ]

        if len(set_props) != 1:
            raise ValueError(
                f"Exactly one must be set, but got {len(set_props)}: "
                f"{', '.join(set_props)}"
            )

        blocks: List[Block] = self.setup_blocks

        if self.code_generator is not None:
            blocks += self.generate_blocks_from_code_generator()

        elif self.blocks is not None:
            blocks += self.blocks

        elif callable(self.tx) or (
            self.tx is not None and self.tx.frames is not None
        ):
            blocks.append(self.generate_block(self.repeat_frame_transaction()))

        elif self.tx is not None:
            gas_limit = (
                self.fork.fork_at(
                    block_number=0, timestamp=0
                ).transaction_gas_limit_cap()
                or self.gas_benchmark_value
            )

            transactions = self.split_transaction(self.tx, gas_limit)

            blocks.append(self.generate_block(transactions))

        else:
            raise ValueError(
                "Cannot create BlockchainTest without a code generator, "
                "transactions, or blocks"
            )

        self.blocks = blocks

    def generate_block(self, txs: List[Transaction]) -> Block:
        """Build the block that carries the benchmark transactions."""
        # An intrinsically invalid transaction takes its block with it.
        error = next((tx.error for tx in txs if tx.error is not None), None)
        return Block(txs=txs, exception=error)

    @property
    def has_invalid_block(self) -> bool:
        """Return whether any block is expected to be rejected."""
        return any(block.exception is not None for block in self.blocks or [])

    @classmethod
    def genesis_pre_allocation(
        cls,
        *,
        fork: Fork | TransitionFork,
        fixture_format: FixtureFormat | LabeledFixtureFormat,
    ) -> Mapping:
        """Return the blockchain pre-allocation of the derived fixture."""
        return BlockchainTest.genesis_pre_allocation(
            fork=fork, fixture_format=fixture_format
        )

    @classmethod
    def pytest_parameter_name(cls) -> str:
        """
        Return the parameter name used in pytest
        to select this spec type.
        """
        return "benchmark_test"

    @classmethod
    def discard_fixture_format_by_marks(
        cls,
        fixture_format: FixtureFormat | LabeledFixtureFormat,
        markers: List[pytest.Mark],
    ) -> bool:
        """
        Discard a fixture format from filling if the
        appropriate marker is used.
        """
        if "blockchain_test_only" in [m.name for m in markers]:
            return fixture_format != BlockchainFixture
        if "blockchain_test_engine_only" in [m.name for m in markers]:
            # Every engine format, not just the plain one: a benchmark
            # marked this way is still meant to be run, and the format
            # a stateful run consumes is an engine format too.
            return fixture_format not in (
                BlockchainEngineFixture,
                BlockchainEngineXFixture,
                BlockchainEngineStatefulFixture,
            )
        return False

    def get_genesis_environment(self) -> Environment:
        """Get the genesis environment for this benchmark test."""
        return self.generate_blockchain_test().get_genesis_environment()

    def split_transaction(
        self, tx: Transaction, gas_limit_cap: int | None
    ) -> List[Transaction]:
        """
        Split a transaction that exceeds the gas
        limit cap into multiple transactions.
        """
        if gas_limit_cap is None:
            tx.gas_limit = HexNumber(self.gas_benchmark_value)
            return [tx]

        if gas_limit_cap >= self.gas_benchmark_value:
            tx.gas_limit = HexNumber(self.gas_benchmark_value)
            return [tx]

        num_splits = math.ceil(self.gas_benchmark_value / gas_limit_cap)
        remaining_gas = self.gas_benchmark_value

        split_transactions = []
        for i in range(num_splits):
            split_tx = tx.model_copy()
            split_tx.gas_limit = HexNumber(
                remaining_gas if i == num_splits - 1 else gas_limit_cap
            )
            remaining_gas -= gas_limit_cap
            split_tx.nonce = HexNumber(tx.nonce + i)
            split_transactions.append(split_tx)

        return split_transactions

    def repeat_frame_transaction(self) -> List[Transaction]:
        """
        Fill the benchmark gas with copies of the frame transaction `tx`,
        calling it for each copy when it is a callable. Each sender's
        copies take consecutive nonces from the nonce its first copy
        carries.
        """
        fork = self.fork.fork_at(block_number=0, timestamp=0)
        frame_tx = self.tx
        assert frame_tx is not None
        first_nonce: Dict[Address, int] = {}
        sent: Counter[Address] = Counter()

        def copy() -> Transaction:
            template = frame_tx() if callable(frame_tx) else frame_tx
            assert template.frames is not None, "not a frame transaction"
            assert template.sender is not None
            sender = Address(template.sender)
            # A callable building each copy from an `EOA` sender takes a
            # new nonce from it every call, so only the first one counts.
            nonce = first_nonce.setdefault(sender, template.nonce)
            nonce += sent[sender]
            sent[sender] += 1
            # Resolving and signing set fields on each frame, so every
            # copy needs its own.
            tx = template.model_copy(
                update={
                    "nonce": HexNumber(nonce),
                    "frames": [f.model_copy() for f in template.frames],
                }
            )
            payer = self.payer(tx) if callable(self.payer) else self.payer
            return tx.resolve_frames(fork, payer=payer, pin_total_gas=False)

        txs = [copy()]
        count = (
            self.gas_benchmark_value
            // txs[0].frame_settlement(fork).block_header_gas_used()
        )
        if count == 0:
            pytest.skip("a frame transaction exceeds the benchmark gas value")
        txs += [copy() for _ in range(1, count)]
        # The copies leave part of the benchmark gas unused, so expect
        # what their payers are charged instead.
        self.expected_benchmark_gas_used = sum(
            tx.frame_settlement(fork).payer_gas_used() for tx in txs
        )
        return txs

    def generate_blocks_from_code_generator(self) -> List[Block]:
        """Generate blocks using the code generator."""
        if self.code_generator is None:
            raise Exception("Code generator is not set")
        self.code_generator.deploy_contracts(
            pre=self.pre, fork=self.fork.fork_at(block_number=0, timestamp=0)
        )
        gas_limit = (
            self.fork.fork_at(
                block_number=0, timestamp=0
            ).transaction_gas_limit_cap()
            or self.gas_benchmark_value
        )
        benchmark_tx = self.code_generator.generate_transaction(
            pre=self.pre, gas_benchmark_value=gas_limit
        )

        execution_txs = self.split_transaction(benchmark_tx, gas_limit)

        return [self.generate_block(execution_txs)]

    def generate_blockchain_test(self) -> BlockchainTest:
        """Create a BlockchainTest from this BenchmarkTest."""
        return BlockchainTest.from_test(
            base_test=self,
            genesis_environment=self.env,
            pre=self.pre,
            post=self.post,
            blocks=self.blocks,
            include_full_post_state_in_output=self.include_full_post_state_in_output,
            include_tx_receipts_in_output=self.include_tx_receipts_in_output,
        )

    @staticmethod
    def _verify_target_opcode_count(
        *,
        target_opcode: Op | OpcodeTarget,
        opcode_count: OpcodeCount,
        expected_opcode_count: int,
        tolerance: float = 0.05,
    ) -> None:
        """Verify target opcode was executed the expected number of times."""
        count_opcode = (
            target_opcode.opcode
            if isinstance(target_opcode, OpcodeTarget)
            else target_opcode
        )
        actual = opcode_count.root.get(count_opcode, 0)
        max_difference = expected_opcode_count * tolerance  # 5% tolerance

        if abs(actual - expected_opcode_count) > max_difference:
            raise ValueError(
                f"Target opcode {target_opcode} count mismatch: "
                f"expected ~{expected_opcode_count} "
                f"(±{tolerance * 100}%), got {actual}"
            )

    def generate(
        self,
        t8n: TransitionTool,
        fixture_format: FixtureFormat | LabeledFixtureFormat,
    ) -> FillResult:
        """Generate the blockchain test fixture."""
        self.check_exception_test(exception=self.has_invalid_block)
        if fixture_format in BlockchainTest.supported_fixture_formats:
            fill_result = self.generate_blockchain_test().generate(
                t8n=t8n, fixture_format=fixture_format
            )

            # Verify target opcode count if specified
            if self.expected_opcode_count is not None:
                target_opcode = self.target_opcode
                assert target_opcode is not None, "target_opcode is not set"
                opcode_count = fill_result.benchmark_opcode_count
                if opcode_count is not None:
                    self._verify_target_opcode_count(
                        target_opcode=target_opcode,
                        opcode_count=opcode_count,
                        expected_opcode_count=self.expected_opcode_count,
                    )

            if self.target_opcode is not None:
                fill_result.metadata["target_opcode"] = str(self.target_opcode)

            if self.has_invalid_block:
                # A rejected block leaves no receipt to read it back from.
                fill_result.metadata["benchmark_gas_used"] = (
                    fill_result.benchmark_gas_used
                )

            return fill_result
        else:
            raise Exception(f"Unsupported fixture format: {fixture_format}")

    def execute(
        self,
        *,
        execute_format: ExecuteFormat | LabeledExecuteFormat,
    ) -> BaseExecute:
        """Execute the benchmark test by sending it to the live network."""
        if execute_format == TransactionPost:
            assert self.blocks is not None
            assert not self.has_invalid_block, (
                "a block the client must reject cannot be delivered over "
                "the transaction RPC"
            )
            return TransactionPost(
                blocks=[block.txs for block in self.blocks],
                post=self.post,
                benchmark_mode=True,
            )
        raise Exception(f"Unsupported execute format: {execute_format}")


BenchmarkTestSpec = Callable[[str], Generator[BenchmarkTest, None, None]]
BenchmarkTestFiller = Type[BenchmarkTest]
