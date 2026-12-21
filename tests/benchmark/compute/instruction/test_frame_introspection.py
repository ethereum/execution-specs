"""
Benchmark the frame transaction introspection instructions of
[EIP-8141](https://eips.ethereum.org/EIPS/eip-8141).

Supported Opcodes:
- TXPARAM
- FRAMEPARAM
- FRAMEDATALOAD
- FRAMEDATACOPY
- HASCLAIM
"""

from enum import IntEnum
from typing import Protocol, Sequence

import pytest
from execution_testing import (
    Alloc,
    BenchmarkTestFiller,
    Bytecode,
    Bytes,
    Environment,
    ExtCallGenerator,
    Fork,
    Frame,
    FrameOutcome,
    Hash,
    JumpLoopGenerator,
    Op,
    Transaction,
)

from tests.benchmark.helper.loops import looped_opcode_count
from tests.benchmark.helper.transactions import even_transaction_gas
from tests.bogota.eip8141_frame_transactions.helpers import APPROVE_ALL
from tests.bogota.eip8141_frame_transactions.spec import Spec, ref_spec_8141

REFERENCE_SPEC_GIT_PATH = ref_spec_8141.git_path
REFERENCE_SPEC_VERSION = ref_spec_8141.version

pytestmark = pytest.mark.valid_from("Bogota")


class LoopFramesBenchmark(Protocol):
    """The function the `benchmark_loop_frames` fixture returns."""

    def __call__(
        self,
        *,
        opcode: Op,
        code_generator: ExtCallGenerator | JumpLoopGenerator,
        proof_frames: Sequence[Frame] = (),
        verify_data: bytes = b"",
        fill_sender_frames: bool = False,
    ) -> None:
        """Fill the benchmark gas with loop frame transactions."""
        ...


@pytest.fixture
def benchmark_loop_frames(
    benchmark_test: BenchmarkTestFiller,
    pre: Alloc,
    fork: Fork,
    gas_benchmark_value: int,
    tx_gas_limit: int,
) -> LoopFramesBenchmark:
    """
    Return a function filling the benchmark gas with copies of one frame
    transaction from a contract sender.

    With `P = len(proof_frames)`, the transaction's frames are:

        Index       Mode     Frame
        0 .. P-1    PROOF    `proof_frames`
        P           VERIFY   the sender approving execution and payment,
                             carrying `verify_data`
        P+1 .. 62   SENDER   only with `fill_sender_frames`: frames
                             entering the warm, codeless coinbase, so
                             `FRAMEPARAM` has completed frames to read
        last        DEFAULT  the loop: running `code_generator`'s setup
                             once, then its attack block until its gas
                             runs out

    The loop frame takes the gas the other frames leave, and the block
    holds as many copies as the benchmark gas allows.
    """

    def benchmark(
        *,
        opcode: Op,
        code_generator: ExtCallGenerator | JumpLoopGenerator,
        proof_frames: Sequence[Frame] = (),
        verify_data: bytes = b"",
        fill_sender_frames: bool = False,
    ) -> None:
        sender = pre.deploy_contract(code=APPROVE_ALL, balance=10**24)
        loop = code_generator.deploy_contracts(pre=pre, fork=fork)
        # The frames left beside the proof, VERIFY and loop frames.
        sender_frames = (
            Spec.MAX_FRAMES - len(proof_frames) - 2
            if fill_sender_frames
            else 0
        )

        def transaction(frame_gas: int) -> Transaction:
            return Transaction(
                sender=sender,
                nonce=1,
                frames=[
                    *proof_frames,
                    Frame.verify(
                        code=APPROVE_ALL,
                        data=verify_data,
                        gas_limit_delta=0,
                        state_gas_limit_delta=0,
                    ),
                    # An empty target would resolve to the sender and rerun
                    # its approval.
                    *(
                        Frame.sender(
                            target=Environment().fee_recipient,
                            code=Bytecode(),
                            warm=True,
                            gas_limit_delta=0,
                            state_gas_limit_delta=0,
                        )
                        for _ in range(sender_frames)
                    ),
                    Frame.default(
                        target=loop,
                        gas_limit=frame_gas,
                        state_gas_limit=0,
                        outcome=FrameOutcome.HALT,
                    ),
                ],
            )

        payload_gas = even_transaction_gas(gas_benchmark_value, tx_gas_limit)
        # Only the loop frame's budget grows, so a probe measures the fixed
        # execution overhead, even where the data floor binds the probe.
        probe_gas = payload_gas // 2
        overhead = (
            transaction(probe_gas)
            .resolve_frames(fork, pin_total_gas=False)
            .frame_settlement(fork)
            .execution_gas
            - probe_gas
        )
        frame_gas = payload_gas - overhead
        assert frame_gas > 0, "the other frames exceed the benchmark gas"
        copies = gas_benchmark_value // payload_gas
        attack_block = code_generator.attack_block
        assert isinstance(attack_block, Bytecode), "one attack block"

        benchmark_test(
            pre=pre,
            target_opcode=opcode,
            tx=transaction(frame_gas),
            expected_opcode_count=copies
            * looped_opcode_count(opcode, attack_block, frame_gas, fork),
        )

    return benchmark


@pytest.mark.repricing
@pytest.mark.parametrize(
    "selector",
    [
        # Every selector is priced alike, but the work behind each is not.
        pytest.param(Spec.TXPARAM_TYPE, id="type"),
        pytest.param(Spec.TXPARAM_NONCE, id="nonce"),
        pytest.param(Spec.TXPARAM_SENDER, id="sender"),
        pytest.param(
            Spec.TXPARAM_MAX_PRIORITY_FEE_PER_GAS,
            id="max_priority_fee_per_gas",
        ),
        pytest.param(Spec.TXPARAM_MAX_FEE, id="max_fee"),
        pytest.param(Spec.TXPARAM_BLOB_COUNT, id="blob_count"),
        pytest.param(Spec.TXPARAM_SIG_HASH, id="sig_hash"),
        pytest.param(Spec.TXPARAM_FRAME_COUNT, id="frame_count"),
        pytest.param(
            Spec.TXPARAM_CURRENT_FRAME_INDEX, id="current_frame_index"
        ),
        pytest.param(Spec.TXPARAM_STATE_GAS_LEFT, id="state_gas_left"),
    ],
)
def test_txparam(
    benchmark_loop_frames: LoopFramesBenchmark,
    selector: int,
) -> None:
    """Benchmark `TXPARAM` reading `selector`."""
    benchmark_loop_frames(
        opcode=Op.TXPARAM,
        code_generator=ExtCallGenerator(attack_block=Op.TXPARAM(selector)),
    )


class FrameParameter(IntEnum):
    """`FRAMEPARAM` selectors, priced alike though their work is not."""

    RESOLVED_TARGET = Spec.FRAMEPARAM_RESOLVED_TARGET
    EXECUTION_GAS_LIMIT = Spec.FRAMEPARAM_EXECUTION_GAS_LIMIT
    MODE = Spec.FRAMEPARAM_MODE
    FLAGS = Spec.FRAMEPARAM_FLAGS
    DATA_LENGTH = Spec.FRAMEPARAM_DATA_LENGTH
    STATUS = Spec.FRAMEPARAM_STATUS
    ALLOWED_SCOPE = Spec.FRAMEPARAM_ALLOWED_SCOPE
    ATOMIC_BATCH = Spec.FRAMEPARAM_ATOMIC_BATCH
    VALUE = Spec.FRAMEPARAM_VALUE
    STATE_GAS_LIMIT = Spec.FRAMEPARAM_STATE_GAS_LIMIT
    EXECUTION_GAS_USED = Spec.FRAMEPARAM_EXECUTION_GAS_USED
    STATE_GAS_USED = Spec.FRAMEPARAM_STATE_GAS_USED

    @property
    def reads_receipt(self) -> bool:
        """Return whether the selector reads only completed frames."""
        return self in (
            FrameParameter.STATUS,
            FrameParameter.EXECUTION_GAS_USED,
            FrameParameter.STATE_GAS_USED,
        )

    def __str__(self) -> str:
        """Return the selector's name as a test id."""
        return self.name.lower()


@pytest.mark.repricing
@pytest.mark.parametrize("selector", list(FrameParameter))
def test_frameparam(
    benchmark_loop_frames: LoopFramesBenchmark,
    selector: FrameParameter,
) -> None:
    """
    Benchmark `FRAMEPARAM` reading `selector` of every frame before the
    loop frame, 62 of them `SENDER` frames.
    """
    benchmark_loop_frames(
        opcode=Op.FRAMEPARAM,
        code_generator=JumpLoopGenerator(
            attack_block=sum(
                (
                    Op.POP(Op.FRAMEPARAM(index, selector))
                    for index in range(Spec.MAX_FRAMES - 1)
                ),
                Bytecode(),
            ),
        ),
        fill_sender_frames=True,
    )


@pytest.mark.repricing
@pytest.mark.parametrize(
    "selector",
    [selector for selector in FrameParameter if not selector.reads_receipt],
)
def test_frameparam_current_frame(
    benchmark_loop_frames: LoopFramesBenchmark,
    selector: FrameParameter,
) -> None:
    """Benchmark `FRAMEPARAM` reading `selector` of the executing frame."""
    benchmark_loop_frames(
        opcode=Op.FRAMEPARAM,
        code_generator=JumpLoopGenerator(
            # The executing frame's index, kept on the stack.
            setup=Op.TXPARAM(Spec.TXPARAM_CURRENT_FRAME_INDEX),
            attack_block=Op.PUSH1[selector] + Op.DUP2 + Op.FRAMEPARAM + Op.POP,
        ),
    )


@pytest.mark.repricing
def test_signature_hash_reads(
    benchmark_loop_frames: LoopFramesBenchmark,
) -> None:
    """
    Benchmark `TXPARAM` reading the signature hash of a transaction whose
    `VERIFY` frame holds 128 KiB of frame data.

    The read price ignores the data, so a client deriving the hash per
    read pays its length per read. The `sig_hash` case of `test_txparam`
    is the control without the data.
    """
    benchmark_loop_frames(
        opcode=Op.TXPARAM,
        code_generator=ExtCallGenerator(
            attack_block=Op.TXPARAM(Spec.TXPARAM_SIG_HASH)
        ),
        verify_data=b"\xff" * (128 * 1024),
    )


@pytest.mark.repricing
@pytest.mark.parametrize("frame_data_size", [0, 31, 32])
def test_framedataload(
    benchmark_loop_frames: LoopFramesBenchmark,
    frame_data_size: int,
) -> None:
    """
    Benchmark `FRAMEDATALOAD` reading the first word of the sender's
    `VERIFY` frame, which holds `frame_data_size` bytes.

    An empty frame reads past its end, and 31 bytes make every load a
    partial, zero-padded word.
    """
    # The pattern of the calldata benchmarks: no byte is zero but one.
    data = Bytes([index % 256 for index in range(frame_data_size)])
    benchmark_loop_frames(
        opcode=Op.FRAMEDATALOAD,
        code_generator=JumpLoopGenerator(
            # Jump to a non-JUMPDEST, halting before the loop, unless the
            # load returns the frame's first word.
            setup=Op.JUMPI(
                0,
                Op.XOR(Op.FRAMEDATALOAD(0, 0), Hash(data, right_padding=True)),
            ),
            attack_block=Op.POP(Op.FRAMEDATALOAD(0, 0)),
        ),
        verify_data=data,
    )


@pytest.mark.repricing
@pytest.mark.parametrize("frame_data_size", [0, 32, 256, 1024])
def test_framedatacopy(
    benchmark_loop_frames: LoopFramesBenchmark,
    frame_data_size: int,
) -> None:
    """
    Benchmark `FRAMEDATACOPY` copying the whole data of the sender's
    `VERIFY` frame, `frame_data_size` bytes, to memory.
    """
    # The pattern of the calldata benchmarks: no byte is zero but one.
    data = Bytes([index % 256 for index in range(frame_data_size)])
    benchmark_loop_frames(
        opcode=Op.FRAMEDATACOPY,
        code_generator=JumpLoopGenerator(
            # Jump to a non-JUMPDEST, halting before the loop, unless the
            # copy starts with the frame's first word.
            setup=Op.FRAMEDATACOPY(
                0, 0, frame_data_size, 0, data_size=frame_data_size
            )
            + Op.JUMPI(
                0,
                Op.XOR(Op.MLOAD(0), Hash(data[:32], right_padding=True)),
            ),
            attack_block=Op.FRAMEDATACOPY(
                0, 0, frame_data_size, 0, data_size=frame_data_size
            ),
        ),
        verify_data=data,
    )


@pytest.mark.repricing
@pytest.mark.parametrize(
    "claim",
    [
        pytest.param("first", id="hit_first_claim"),
        pytest.param("last", id="hit_last_claim"),
        pytest.param("missing", id="miss"),
    ],
)
def test_hasclaim(
    benchmark_loop_frames: LoopFramesBenchmark,
    pre: Alloc,
    claim: str,
) -> None:
    """
    Benchmark `HASCLAIM` testing one claim against the largest claim set:
    a proof frame in every frame but the `VERIFY` and loop frames.

    A client scanning the claims in frame order finds the first one at
    once, the last one after every other, and a missing one never.
    """
    verifier = pre.deploy_contract(code=Op.STOP)
    key = Hash(1)
    # Every proof frame claims the same verifier and key, so each one
    # differs from the claim tested only in its message.
    messages = [Hash(index + 1) for index in range(Spec.MAX_FRAMES - 2)]
    match claim:
        case "first":
            tested = messages[0]
        case "last":
            tested = messages[-1]
        case "missing":
            tested = Hash(len(messages) + 1)
        case _:
            raise ValueError(f"unknown claim: {claim}")

    benchmark_loop_frames(
        opcode=Op.HASCLAIM,
        proof_frames=[
            Frame.proof(
                target=verifier,
                key=key,
                msg=message,
                proof=b"",
                code=Op.STOP,
                gas_limit_delta=0,
            )
            for message in messages
        ],
        code_generator=JumpLoopGenerator(
            # Jump to a non-JUMPDEST, halting before the loop, unless the
            # claim tests as the case names.
            setup=Op.JUMPI(
                0,
                Op.HASCLAIM(verifier, key, tested)
                if claim == "missing"
                else Op.ISZERO(Op.HASCLAIM(verifier, key, tested)),
            ),
            attack_block=Op.POP(Op.HASCLAIM(verifier, key, tested)),
        ),
    )
