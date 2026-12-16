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

from typing import Any, Callable

import pytest
from execution_testing import (
    Alloc,
    BenchmarkTestFiller,
    Bytecode,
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
from tests.bogota.eip8141_frame_transactions.proof_helpers import DIGEST
from tests.bogota.eip8141_frame_transactions.spec import Spec, ref_spec_8141

REFERENCE_SPEC_GIT_PATH = ref_spec_8141.git_path
REFERENCE_SPEC_VERSION = ref_spec_8141.version

pytestmark = pytest.mark.valid_from("Bogota")

READABLE_LENGTH = 32
"""Bytes of data per readable frame."""

LOOP_FRAME = Spec.MAX_FRAMES - 1

READABLE_FRAMES = range(LOOP_FRAME)
"""Frames completed before the loop runs, so every parameter is readable."""

DATA_FRAMES = range(2, LOOP_FRAME)
"""Frames after the sender's proof frame and its `VERIFY` frame."""


def sweep(instruction: Any, indices: range, param: int) -> Bytecode:
    """Return `instruction` reading `param` at every one of `indices`."""
    return sum(
        (Op.POP(instruction(index, param)) for index in indices),
        Bytecode(),
    )


def loop_frame_gas(
    transaction: Callable[..., Transaction], fork: Fork, payload_gas: int
) -> int:
    """
    Return the gas of the loop frame that `transaction` takes as its first
    argument, for the transaction to use `payload_gas`.
    """
    # Only the frame budget grows, so one probe large enough for the
    # execution dimension to bind measures the fixed overhead.
    probe_gas = payload_gas // 2
    overhead = (
        transaction(probe_gas, nonce=0)
        .resolve_frames(fork, pin_total_gas=False)
        .frame_settlement(fork)
        .block_gas_used()
        - probe_gas
    )
    return payload_gas - overhead


@pytest.mark.repricing
@pytest.mark.parametrize(
    "opcode,attack_block",
    [
        # Every selector is priced alike, but the work behind each is not.
        pytest.param(
            Op.TXPARAM,
            Op.TXPARAM(Spec.TXPARAM_TYPE),
            id="txparam_type",
        ),
        pytest.param(
            Op.TXPARAM,
            Op.TXPARAM(Spec.TXPARAM_NONCE),
            id="txparam_nonce",
        ),
        pytest.param(
            Op.TXPARAM,
            Op.TXPARAM(Spec.TXPARAM_SENDER),
            id="txparam_sender",
        ),
        pytest.param(
            Op.TXPARAM,
            Op.TXPARAM(Spec.TXPARAM_MAX_PRIORITY_FEE_PER_GAS),
            id="txparam_max_priority_fee_per_gas",
        ),
        pytest.param(
            Op.TXPARAM,
            Op.TXPARAM(Spec.TXPARAM_MAX_FEE),
            id="txparam_max_fee",
        ),
        pytest.param(
            Op.TXPARAM,
            Op.TXPARAM(Spec.TXPARAM_BLOB_COUNT),
            id="txparam_blob_count",
        ),
        pytest.param(
            Op.TXPARAM,
            Op.TXPARAM(Spec.TXPARAM_SIG_HASH),
            id="txparam_sig_hash",
        ),
        pytest.param(
            Op.TXPARAM,
            Op.TXPARAM(Spec.TXPARAM_FRAME_COUNT),
            id="txparam_frame_count",
        ),
        pytest.param(
            Op.TXPARAM,
            Op.TXPARAM(Spec.TXPARAM_CURRENT_FRAME_INDEX),
            id="txparam_current_frame_index",
        ),
        pytest.param(
            Op.TXPARAM,
            Op.TXPARAM(Spec.TXPARAM_STATE_GAS_LEFT),
            id="txparam_state_gas_left",
        ),
        pytest.param(
            Op.FRAMEPARAM,
            sweep(
                Op.FRAMEPARAM,
                READABLE_FRAMES,
                Spec.FRAMEPARAM_RESOLVED_TARGET,
            ),
            id="frameparam_resolved_target",
        ),
        pytest.param(
            Op.FRAMEPARAM,
            sweep(
                Op.FRAMEPARAM,
                READABLE_FRAMES,
                Spec.FRAMEPARAM_EXECUTION_GAS_LIMIT,
            ),
            id="frameparam_execution_gas_limit",
        ),
        pytest.param(
            Op.FRAMEPARAM,
            sweep(
                Op.FRAMEPARAM,
                READABLE_FRAMES,
                Spec.FRAMEPARAM_MODE,
            ),
            id="frameparam_mode",
        ),
        pytest.param(
            Op.FRAMEPARAM,
            sweep(
                Op.FRAMEPARAM,
                READABLE_FRAMES,
                Spec.FRAMEPARAM_FLAGS,
            ),
            id="frameparam_flags",
        ),
        pytest.param(
            Op.FRAMEPARAM,
            sweep(
                Op.FRAMEPARAM,
                READABLE_FRAMES,
                Spec.FRAMEPARAM_DATA_LENGTH,
            ),
            id="frameparam_data_length",
        ),
        pytest.param(
            Op.FRAMEPARAM,
            sweep(
                Op.FRAMEPARAM,
                READABLE_FRAMES,
                Spec.FRAMEPARAM_STATUS,
            ),
            id="frameparam_status",
        ),
        pytest.param(
            Op.FRAMEPARAM,
            sweep(
                Op.FRAMEPARAM,
                READABLE_FRAMES,
                Spec.FRAMEPARAM_ALLOWED_SCOPE,
            ),
            id="frameparam_allowed_scope",
        ),
        pytest.param(
            Op.FRAMEPARAM,
            sweep(
                Op.FRAMEPARAM,
                READABLE_FRAMES,
                Spec.FRAMEPARAM_ATOMIC_BATCH,
            ),
            id="frameparam_atomic_batch",
        ),
        pytest.param(
            Op.FRAMEPARAM,
            sweep(
                Op.FRAMEPARAM,
                READABLE_FRAMES,
                Spec.FRAMEPARAM_VALUE,
            ),
            id="frameparam_value",
        ),
        pytest.param(
            Op.FRAMEPARAM,
            sweep(
                Op.FRAMEPARAM,
                READABLE_FRAMES,
                Spec.FRAMEPARAM_STATE_GAS_LIMIT,
            ),
            id="frameparam_state_gas_limit",
        ),
        pytest.param(
            Op.FRAMEPARAM,
            sweep(
                Op.FRAMEPARAM,
                READABLE_FRAMES,
                Spec.FRAMEPARAM_EXECUTION_GAS_USED,
            ),
            id="frameparam_execution_gas_used",
        ),
        pytest.param(
            Op.FRAMEPARAM,
            sweep(
                Op.FRAMEPARAM,
                READABLE_FRAMES,
                Spec.FRAMEPARAM_STATE_GAS_USED,
            ),
            id="frameparam_state_gas_used",
        ),
        pytest.param(
            Op.FRAMEDATALOAD,
            sum(
                (Op.POP(Op.FRAMEDATALOAD(0, frame)) for frame in DATA_FRAMES),
                Bytecode(),
            ),
            id="framedataload_in_range",
        ),
        pytest.param(
            Op.FRAMEDATALOAD,
            sum(
                (
                    Op.POP(Op.FRAMEDATALOAD(READABLE_LENGTH, frame))
                    for frame in DATA_FRAMES
                ),
                Bytecode(),
            ),
            id="framedataload_past_end",
        ),
        # Priced as CALLDATACOPY, so the copy size moves their cost.
        pytest.param(
            Op.FRAMEDATACOPY,
            sum(
                (Op.FRAMEDATACOPY(0, 0, 0, frame) for frame in DATA_FRAMES),
                Bytecode(),
            ),
            id="framedatacopy_size_0",
        ),
        pytest.param(
            Op.FRAMEDATACOPY,
            sum(
                (
                    Op.FRAMEDATACOPY(0, 0, 32, frame, data_size=32)
                    for frame in DATA_FRAMES
                ),
                Bytecode(),
            ),
            id="framedatacopy_size_32",
        ),
    ],
)
def test_frame_introspection(
    benchmark_test: BenchmarkTestFiller,
    pre: Alloc,
    fork: Fork,
    gas_benchmark_value: int,
    tx_gas_limit: int,
    opcode: Op,
    attack_block: Bytecode,
) -> None:
    """Benchmark a frame transaction introspection instruction."""
    sender = pre.fund_eoa()
    # ExtCallGenerator's stack bound does not allow for a two-input
    # instruction's extra peak, so those POP and loop in place.
    generator = (
        ExtCallGenerator
        if attack_block.pushed_stack_items > attack_block.popped_stack_items
        else JumpLoopGenerator
    )
    loop = generator(attack_block=attack_block).deploy_contracts(
        pre=pre, fork=fork
    )

    def transaction(frame_gas: int, **overrides: Any) -> Transaction:
        return Transaction(
            sender=sender,
            frames=[
                Frame.verify(
                    code=Bytecode(),
                    gas_limit_delta=0,
                    state_gas_limit_delta=0,
                ),
                *(
                    Frame.sender(
                        code=Bytecode(),
                        data=frame.to_bytes(READABLE_LENGTH, "big"),
                        gas_limit_delta=0,
                        state_gas_limit_delta=0,
                    )
                    for frame in DATA_FRAMES
                ),
                Frame.default(
                    target=loop,
                    data=LOOP_FRAME.to_bytes(READABLE_LENGTH, "big"),
                    gas_limit=frame_gas,
                    state_gas_limit=0,
                    outcome=FrameOutcome.HALT,
                ),
            ],
            **overrides,
        )

    payload_gas = even_transaction_gas(gas_benchmark_value, tx_gas_limit)
    frame_gas = loop_frame_gas(transaction, fork, payload_gas)
    copies = gas_benchmark_value // payload_gas

    benchmark_test(
        pre=pre,
        target_opcode=opcode,
        tx=transaction(frame_gas),
        expected_opcode_count=copies
        * looped_opcode_count(opcode, attack_block, frame_gas, fork),
    )


@pytest.mark.repricing
@pytest.mark.parametrize(
    "claims", ["the_senders_only", "one_repeated", "distinct"]
)
def test_hasclaim(
    benchmark_test: BenchmarkTestFiller,
    pre: Alloc,
    fork: Fork,
    gas_benchmark_value: int,
    tx_gas_limit: int,
    claims: str,
) -> None:
    """
    Benchmark `HASCLAIM` testing for a claim that no proof frame proves,
    so it compares the claim of every proof frame: the sender's alone, or
    with it as many more as fit, all proving one claim or each its own.
    """
    sender = pre.fund_eoa()
    verifier = pre.deploy_contract(code=Op.STOP)
    key = Hash(1)
    proof_frames = Spec.MAX_FRAMES - 3
    if claims == "the_senders_only":
        msgs = []
    elif claims == "one_repeated":
        msgs = [DIGEST] * proof_frames
    elif claims == "distinct":
        msgs = [Hash(index) for index in range(1, proof_frames + 1)]
    else:
        raise ValueError(claims)
    assert Hash(0) not in msgs
    assert len(set(msgs)) == {"the_senders_only": 0, "one_repeated": 1}.get(
        claims, proof_frames
    )
    # Each result is the next message: zero, which no proof frame claims
    # since a zero message there stands for the signature hash. Every
    # proof frame shares the verifier and key tested, so none can be
    # told apart before its message.
    attack_block = Op.PUSH32(key) + Op.PUSH20(verifier) + Op.HASCLAIM
    loop = JumpLoopGenerator(
        setup=Op.PUSH0, attack_block=attack_block
    ).deploy_contracts(pre=pre, fork=fork)

    def transaction(frame_gas: int, **overrides: Any) -> Transaction:
        return Transaction(
            sender=sender,
            frames=[
                Frame.proof(sender),
                *(
                    Frame.proof(
                        target=verifier,
                        key=key,
                        msg=msg,
                        proof=b"",
                        code=Op.STOP,
                        gas_limit_delta=0,
                    )
                    for msg in msgs
                ),
                Frame.verify(
                    code=Bytecode(),
                    gas_limit_delta=0,
                    state_gas_limit_delta=0,
                ),
                Frame.default(
                    target=loop,
                    gas_limit=frame_gas,
                    state_gas_limit=0,
                    outcome=FrameOutcome.HALT,
                ),
            ],
            **overrides,
        )

    payload_gas = even_transaction_gas(gas_benchmark_value, tx_gas_limit)
    frame_gas = loop_frame_gas(transaction, fork, payload_gas)
    copies = gas_benchmark_value // payload_gas

    benchmark_test(
        pre=pre,
        target_opcode=Op.HASCLAIM,
        tx=transaction(frame_gas),
        expected_opcode_count=copies
        * looped_opcode_count(Op.HASCLAIM, attack_block, frame_gas, fork),
    )


@pytest.mark.repricing
def test_txparam_chained(
    benchmark_test: BenchmarkTestFiller,
    pre: Alloc,
    fork: Fork,
    gas_benchmark_value: int,
    tx_gas_limit: int,
) -> None:
    """
    Benchmark `TXPARAM` alone in the loop, with no push or pop around it:
    the transaction has as many frames as the value that selects the frame
    count, so each result is the selector of the next read.
    """
    sender = pre.deploy_contract(code=APPROVE_ALL, balance=10**24)
    selector = Spec.TXPARAM_FRAME_COUNT
    attack_block = Bytecode() + Op.TXPARAM
    loop = JumpLoopGenerator(
        setup=Op.PUSH1(selector), attack_block=attack_block
    ).deploy_contracts(pre=pre, fork=fork)

    def transaction(frame_gas: int, **overrides: Any) -> Transaction:
        frames = [
            Frame.verify(
                code=APPROVE_ALL, gas_limit_delta=0, state_gas_limit_delta=0
            ),
            # The coinbase is warm and has no code.
            *(
                Frame.sender(
                    target=Environment().fee_recipient,
                    code=Bytecode(),
                    warm=True,
                    gas_limit_delta=0,
                    state_gas_limit_delta=0,
                )
                for _ in range(selector - 2)
            ),
            Frame.default(
                target=loop,
                gas_limit=frame_gas,
                state_gas_limit=0,
                outcome=FrameOutcome.HALT,
            ),
        ]
        assert len(frames) == selector
        return Transaction(sender=sender, frames=frames, **overrides)

    payload_gas = even_transaction_gas(gas_benchmark_value, tx_gas_limit)
    frame_gas = loop_frame_gas(transaction, fork, payload_gas)
    copies = gas_benchmark_value // payload_gas

    benchmark_test(
        pre=pre,
        target_opcode=Op.TXPARAM,
        tx=transaction(frame_gas, nonce=1),
        expected_opcode_count=copies
        * looped_opcode_count(Op.TXPARAM, attack_block, frame_gas, fork),
    )


LARGE_FRAME_BYTES = 64 * 1024
"""Bytes of data in the one large frame that the reads below target."""


@pytest.mark.repricing
@pytest.mark.parametrize(
    "data_bytes",
    [
        pytest.param(READABLE_LENGTH, id="one_word_frame"),
        pytest.param(LARGE_FRAME_BYTES, id="64KiB_frame"),
    ],
)
@pytest.mark.parametrize(
    "read", ["load_last_word", "load_across_the_end", "copy_64KiB"]
)
def test_frame_data_reads(
    benchmark_test: BenchmarkTestFiller,
    pre: Alloc,
    fork: Fork,
    gas_benchmark_value: int,
    tx_gas_limit: int,
    data_bytes: int,
    read: str,
) -> None:
    """
    Benchmark reads of one frame's data, small or large, inside it and
    past its end, where a read is zero-filled.
    """
    sender = pre.deploy_contract(code=APPROVE_ALL, balance=10**24)
    data_frame = 1
    if read == "load_last_word":
        opcode = Op.FRAMEDATALOAD
        attack_block = Op.POP(Op.FRAMEDATALOAD(data_bytes - 32, data_frame))
    elif read == "load_across_the_end":
        opcode = Op.FRAMEDATALOAD
        attack_block = Op.POP(Op.FRAMEDATALOAD(data_bytes - 1, data_frame))
    elif read == "copy_64KiB":
        # The whole of the large frame, and mostly zero fill of the small.
        opcode = Op.FRAMEDATACOPY
        attack_block = Op.FRAMEDATACOPY(
            0, 0, LARGE_FRAME_BYTES, data_frame, data_size=LARGE_FRAME_BYTES
        )
    else:
        raise ValueError(read)
    loop = JumpLoopGenerator(attack_block=attack_block).deploy_contracts(
        pre=pre, fork=fork
    )

    def transaction(frame_gas: int, **overrides: Any) -> Transaction:
        return Transaction(
            sender=sender,
            frames=[
                Frame.verify(
                    code=APPROVE_ALL,
                    gas_limit_delta=0,
                    state_gas_limit_delta=0,
                ),
                # The coinbase is warm and has no code.
                Frame.sender(
                    target=Environment().fee_recipient,
                    code=Bytecode(),
                    warm=True,
                    data=b"\xff" * data_bytes,
                    gas_limit_delta=0,
                    state_gas_limit_delta=0,
                ),
                Frame.default(
                    target=loop,
                    gas_limit=frame_gas,
                    state_gas_limit=0,
                    outcome=FrameOutcome.HALT,
                ),
            ],
            **overrides,
        )

    built = transaction(0).frames
    assert built is not None and len(built[data_frame].data) == data_bytes
    payload_gas = even_transaction_gas(gas_benchmark_value, tx_gas_limit)
    # `loop_frame_gas` probes with half the payload, which the data
    # frame's floor must leave room for.
    if (
        payload_gas
        < 2
        * transaction(0)
        .resolve_frames(fork, pin_total_gas=False)
        .frame_settlement(fork)
        .block_gas_used()
    ):
        pytest.skip("the data frame takes most of the benchmark gas value")
    frame_gas = loop_frame_gas(transaction, fork, payload_gas)
    copies = gas_benchmark_value // payload_gas

    benchmark_test(
        pre=pre,
        target_opcode=opcode,
        tx=transaction(frame_gas, nonce=1),
        expected_opcode_count=copies
        * looped_opcode_count(opcode, attack_block, frame_gas, fork),
    )
