"""
Benchmark the worst cases of an
[EIP-8141](https://eips.ethereum.org/EIPS/eip-8141) frame transaction.

Each test fills a block with work a client repeats per frame or per
call that the frame itself does not pay for. Senders are contracts
approving from their own code, so no proof frame proves the sender.
"""

import itertools
from typing import Any, List

import pytest
from execution_testing import (
    EOA,
    Account,
    Address,
    Alloc,
    BenchmarkTestFiller,
    Block,
    Bytecode,
    Environment,
    ExtCallGenerator,
    Fork,
    Frame,
    FrameOutcome,
    Hash,
    IteratingBytecode,
    LeanSphincsKey,
    Op,
    P256Signer,
    Signer,
    Transaction,
    TransactionReceipt,
    TransactionWithCost,
    While,
)

from tests.benchmark.helper.loops import looped_opcode_count
from tests.benchmark.helper.transactions import (
    even_transaction_gas,
)
from tests.bogota.eip8141_frame_transactions.helpers import APPROVE_ALL
from tests.bogota.eip8141_frame_transactions.proof_helpers import DIGEST
from tests.bogota.eip8141_frame_transactions.spec import Spec, ref_spec_8141

REFERENCE_SPEC_GIT_PATH = ref_spec_8141.git_path
REFERENCE_SPEC_VERSION = ref_spec_8141.version

pytestmark = pytest.mark.valid_from("Bogota")


@pytest.mark.repricing
@pytest.mark.with_all_protocol_verifiers
@pytest.mark.parametrize(
    "batch_size",
    [1, 16, pytest.param(Spec.MAX_FRAMES - 2, id="batch_size_max")],
)
def test_signature_batch_size(
    benchmark_test: BenchmarkTestFiller,
    pre: Alloc,
    fork: Fork,
    protocol_verifier: Address,
    batch_size: int,
) -> None:
    """
    Fill a block with proof frames batched `batch_size` per transaction,
    or the most the transaction gas limit cap allows if that is fewer.

    Every proof frame runs before any other frame.
    """
    sender = pre.deploy_contract(code=APPROVE_ALL, balance=10**24)
    target = pre.deploy_contract(code=Op.STOP)

    def proof(index: int) -> Frame:
        signer: Signer
        if protocol_verifier == EOA.proof_verifier:
            signer = pre.fund_eoa(amount=0)
        elif protocol_verifier == P256Signer.proof_verifier:
            signer = P256Signer(index + 1)
        elif protocol_verifier == LeanSphincsKey.proof_verifier:
            signer = LeanSphincsKey(Hash(index + 1))
        else:
            raise ValueError(f"no signer for {protocol_verifier}")
        return Frame.proof(signer, msg=DIGEST)

    proofs = [proof(index) for index in range(batch_size)]

    def transaction(proof_count: int) -> Transaction:
        return Transaction(
            sender=sender,
            nonce=1,
            frames=[
                *(frame.model_copy() for frame in proofs[:proof_count]),
                Frame.verify(
                    code=APPROVE_ALL,
                    gas_limit_delta=0,
                    state_gas_limit_delta=0,
                ),
                Frame.sender(
                    target=target,
                    code=Op.STOP,
                    gas_limit_delta=0,
                    state_gas_limit_delta=0,
                ),
            ],
        )

    def fits_the_cap(proof_count: int) -> bool:
        settlement = (
            transaction(proof_count)
            .resolve_frames(fork, pin_total_gas=False)
            .frame_settlement(fork)
        )
        cap = fork.transaction_gas_limit_cap()
        return cap is None or (
            max(settlement.execution_gas, settlement.calldata_floor) <= cap
        )

    # The data floor of a full batch of leanSPHINCS proofs is above the
    # cap, so no block could include it. Only the largest batch shrinks.
    if batch_size == Spec.MAX_FRAMES - 2:
        while not fits_the_cap(batch_size):
            batch_size -= 1
        assert batch_size > 16, "the largest batch is no larger than 16"

    benchmark_test(pre=pre, tx=transaction(batch_size))


@pytest.mark.repricing
@pytest.mark.parametrize("frame_count", [1, 16, 63])
def test_frame_logs(
    benchmark_test: BenchmarkTestFiller,
    pre: Alloc,
    frame_count: int,
) -> None:
    """
    Fill a block with a fixed number of logs per frame over
    `frame_count` frames.

    Each frame owns a sub-receipt, so a client re-walking the logs at
    every frame boundary does work growing with frames as well as logs.
    """
    sender = pre.deploy_contract(code=APPROVE_ALL, balance=10**24)
    # Expand memory once so each log pays only for its own data.
    log_size = 1024
    emitter_code = (
        Op.MSTORE8(
            log_size - 1, 0, new_memory_size=log_size, old_memory_size=0
        )
        + Op.LOG0(
            0,
            log_size,
            # gas accounting
            data_size=log_size,
            new_memory_size=log_size,
            old_memory_size=log_size,
        )
        * 16
        + Op.STOP
    )
    emitter = pre.deploy_contract(code=emitter_code)

    frames: List[Frame] = [
        Frame.verify(
            code=APPROVE_ALL, gas_limit_delta=0, state_gas_limit_delta=0
        )
    ]
    for index in range(frame_count):
        frames.append(
            Frame.sender(
                target=emitter,
                code=emitter_code,
                warm=index > 0,
                gas_limit_delta=0,
                state_gas_limit_delta=0,
            )
        )

    benchmark_test(
        pre=pre,
        tx=Transaction(sender=sender, nonce=1, frames=frames),
    )


@pytest.mark.repricing
@pytest.mark.parametrize("outstanding_slots", [0, 64])
def test_late_frame_calls(
    benchmark_test: BenchmarkTestFiller,
    pre: Alloc,
    outstanding_slots: bool,
) -> None:
    """
    Fill a block with calling frames behind a frame that leaves
    state-gas charges outstanding.

    A client snapshotting state-gas ownership around each call repeats
    that work per call, which the calls do not pay for.
    """
    sender = pre.deploy_contract(code=APPROVE_ALL, balance=10**24)
    callee = pre.deploy_contract(code=Op.STOP)
    # Deployed per transaction, so every SSTORE creates a slot.
    creator_code = (
        sum(
            (
                Op.SSTORE(
                    key,
                    1,
                    # gas accounting
                    key_warm=False,
                    original_value=0,
                    current_value=0,
                    new_value=1,
                )
                for key in range(outstanding_slots)
            ),
            Bytecode(),
        )
        # Warm the callee for the calling frames.
        + Op.POP(Op.STATICCALL(address=callee, address_warm=False))
        + Op.STOP
    )
    caller_code = (
        Op.POP(Op.STATICCALL(address=callee, address_warm=True)) * 64 + Op.STOP
    )
    caller = pre.deploy_contract(code=caller_code)

    def frames(frame_count: int) -> List[Frame]:
        frame_list: List[Frame] = [
            Frame.verify(
                code=APPROVE_ALL, gas_limit_delta=0, state_gas_limit_delta=0
            ),
            Frame.sender(
                target=pre.deploy_contract(code=creator_code),
                code=creator_code,
                gas_limit_delta=0,
                state_gas_limit_delta=0,
            ),
        ]
        for index in range(len(frame_list), frame_count):
            frame_list.append(
                Frame.sender(
                    target=caller,
                    code=caller_code,
                    warm=index > 2,
                    gas_limit_delta=0,
                    state_gas_limit_delta=0,
                )
            )
        return frame_list

    benchmark_test(
        pre=pre,
        tx=lambda: Transaction(
            sender=sender, nonce=1, frames=frames(Spec.MAX_FRAMES)
        ),
    )


@pytest.mark.repricing
@pytest.mark.parametrize(
    "carrier",
    [
        pytest.param("frame_data", id="frame_data"),
        pytest.param("proof", id="proof"),
    ],
)
def test_oversized_payload(
    benchmark_test: BenchmarkTestFiller,
    pre: Alloc,
    carrier: str,
) -> None:
    """
    Fill a block with one large payload per transaction, as frame data
    or as a proof.

    The signature hash walks frame data but elides a proof, so only the
    proof's verifier reads it.
    """
    sender = pre.deploy_contract(code=APPROVE_ALL, balance=10**24)
    target = pre.deploy_contract(code=Op.STOP)
    accepting_verifier = pre.deploy_contract(code=Op.STOP)
    payload = b"\xff" * (128 * 1024)

    benchmark_test(
        pre=pre,
        tx=Transaction(
            sender=sender,
            nonce=1,
            frames=[
                *(
                    [
                        Frame.proof(
                            target=accepting_verifier,
                            key=Hash(1),
                            msg=DIGEST,
                            proof=payload,
                            code=Op.STOP,
                            gas_limit_delta=0,
                        )
                    ]
                    if carrier == "proof"
                    else []
                ),
                Frame.verify(
                    code=APPROVE_ALL,
                    gas_limit_delta=0,
                    state_gas_limit_delta=0,
                ),
                Frame.default(
                    target=target,
                    code=Op.STOP,
                    data=payload if carrier == "frame_data" else b"",
                    gas_limit_delta=0,
                    state_gas_limit_delta=0,
                ),
            ],
        ),
    )


@pytest.mark.repricing
def test_atomic_batch_rollback(
    benchmark_test: BenchmarkTestFiller,
    pre: Alloc,
) -> None:
    """
    Fill a block with the largest atomic batch, failing on its last
    frame, so one rollback undoes the most journaled work.
    """
    sender = pre.deploy_contract(code=APPROVE_ALL, balance=10**24)
    log_size = 1024
    writer_code = (
        Op.MSTORE8(log_size - 1, 0, new_memory_size=1024, old_memory_size=0)
        + Op.LOG0(
            0,
            log_size,
            # gas accounting
            data_size=log_size,
            new_memory_size=log_size,
            old_memory_size=log_size,
        )
        * 8
        + Op.STOP
    )
    writer = pre.deploy_contract(code=writer_code)
    reverter_code = Op.REVERT(0, 0)
    reverter = pre.deploy_contract(code=reverter_code)

    def frames(frame_count: int) -> List[Frame]:
        frame_list: List[Frame] = [
            Frame.verify(
                code=APPROVE_ALL, gas_limit_delta=0, state_gas_limit_delta=0
            )
        ]
        for index in range(len(frame_list), frame_count - 1):
            frame_list.append(
                Frame.sender(
                    flags=Spec.ATOMIC_BATCH_FLAG,
                    target=writer,
                    code=writer_code,
                    warm=index > 1,
                    outcome=FrameOutcome.UNROLLED,
                    gas_limit_delta=0,
                    state_gas_limit_delta=0,
                )
            )
        frame_list.append(
            Frame.sender(
                target=reverter,
                code=reverter_code,
                outcome=FrameOutcome.REVERT,
                gas_limit_delta=0,
                state_gas_limit_delta=0,
            )
        )
        return frame_list

    benchmark_test(
        pre=pre,
        tx=Transaction(
            sender=sender,
            nonce=1,
            frames=frames(Spec.MAX_FRAMES),
        ),
    )


@pytest.mark.repricing
@pytest.mark.parametrize("churned_slots", [0, 32])
def test_state_gas_refill_churn(
    benchmark_test: BenchmarkTestFiller,
    pre: Alloc,
    fork: Fork,
    churned_slots: int,
) -> None:
    """
    Fill a block with frames clearing slots an earlier frame created.

    The refill is credited back to the creating frame, reaching into a
    receipt the transaction has already written.
    """
    sender = pre.deploy_contract(code=APPROVE_ALL, balance=10**24)

    # A refill is keyed by slot, so one contract creates and clears.
    def churn_code(**charge: Any) -> Bytecode:
        return (
            sum(
                (
                    Op.SSTORE(key, Op.CALLDATALOAD(0), **charge)
                    for key in range(churned_slots)
                ),
                Bytecode(),
            )
            + Op.STOP
        )

    # Same bytes, priced as creating and as clearing respectively.
    creating_code = churn_code(
        key_warm=False, original_value=0, current_value=0, new_value=1
    )
    clearing_code = churn_code(
        key_warm=True, original_value=0, current_value=1, new_value=0
    )
    churner = pre.deploy_contract(code=creating_code)
    benchmark_test(
        pre=pre,
        post={
            churner: Account(storage=dict.fromkeys(range(churned_slots), 0))
        },
        tx=Transaction(
            sender=sender,
            nonce=1,
            frames=[
                Frame.verify(
                    code=APPROVE_ALL,
                    gas_limit_delta=0,
                    state_gas_limit_delta=0,
                ),
                Frame.default(
                    target=churner,
                    code=creating_code,
                    data=(1).to_bytes(32, "big"),
                    gas_limit_delta=0,
                    state_gas_limit_delta=0,
                    # Refilled by the clearing frame.
                    state_gas_used=0,
                ),
                Frame.default(
                    target=churner,
                    code=clearing_code,
                    data=bytes(32),
                    warm=True,
                    # EIP-2200 needs more than the call stipend left to SSTORE.
                    gas_limit_delta=fork.gas_costs().CALL_STIPEND + 1,
                    state_gas_limit=0,
                    state_gas_used=0,
                ),
            ],
        ),
    )


@pytest.mark.repricing
@pytest.mark.parametrize("warm_keys", [0, 2048])
def test_warm_set_amplification(
    benchmark_test: BenchmarkTestFiller,
    pre: Alloc,
    warm_keys: int,
) -> None:
    """
    Fill a block with cheap frames behind a frame warming many slots.

    Every later frame inherits the shared warm set for the price of a
    frame, however large it grew.
    """
    sender = pre.deploy_contract(code=APPROVE_ALL, balance=10**24)
    warming_code = (
        sum(
            (
                Op.POP(Op.SLOAD(key, key_warm=False))
                for key in range(warm_keys)
            ),
            Bytecode(),
        )
        + Op.STOP
    )
    warmer = pre.deploy_contract(code=warming_code)

    def frames(frame_count: int) -> List[Frame]:
        frame_list: List[Frame] = [
            Frame.verify(
                code=APPROVE_ALL, gas_limit_delta=0, state_gas_limit_delta=0
            ),
            Frame.sender(
                target=warmer,
                code=warming_code,
                gas_limit_delta=0,
                state_gas_limit_delta=0,
            ),
        ]
        # The coinbase is warm and codeless; an empty target would
        # resolve to the sender and rerun its approval.
        for _ in range(len(frame_list), frame_count):
            frame_list.append(
                Frame.sender(
                    target=Environment().fee_recipient,
                    code=Bytecode(),
                    warm=True,
                    gas_limit_delta=0,
                    state_gas_limit_delta=0,
                )
            )
        return frame_list

    benchmark_test(
        pre=pre,
        tx=Transaction(
            sender=sender,
            nonce=1,
            frames=frames(Spec.MAX_FRAMES),
        ),
    )


@pytest.mark.repricing
@pytest.mark.parametrize("transient_slots", [0, 512])
def test_transient_storage_boundaries(
    benchmark_test: BenchmarkTestFiller,
    pre: Alloc,
    transient_slots: int,
) -> None:
    """
    Fill a block with frames that each fill transient storage the frame
    boundary then discards.
    """
    sender = pre.deploy_contract(code=APPROVE_ALL, balance=10**24)
    # Frame data offsets the keys, so no two frames touch the same key.
    filler_code = (
        sum(
            (
                Op.TSTORE(Op.ADD(Op.CALLDATALOAD(0), offset), 1)
                for offset in range(transient_slots)
            ),
            Bytecode(),
        )
        + Op.STOP
    )
    filler = pre.deploy_contract(code=filler_code)

    def frames(frame_count: int) -> List[Frame]:
        frame_list: List[Frame] = [
            Frame.verify(
                code=APPROVE_ALL, gas_limit_delta=0, state_gas_limit_delta=0
            )
        ]
        for index in range(len(frame_list), frame_count):
            frame_list.append(
                Frame.sender(
                    target=filler,
                    code=filler_code,
                    data=((index - 1) * transient_slots).to_bytes(32, "big"),
                    warm=index > 1,
                    gas_limit_delta=0,
                    state_gas_limit_delta=0,
                )
            )
        return frame_list

    benchmark_test(
        pre=pre,
        tx=Transaction(
            sender=sender,
            nonce=1,
            frames=frames(Spec.MAX_FRAMES),
        ),
    )


@pytest.mark.repricing
@pytest.mark.parametrize("slots_per_frame", [0, 64])
def test_cold_storage_cache_eviction(
    benchmark_test: BenchmarkTestFiller,
    pre: Alloc,
    slots_per_frame: int,
) -> None:
    """
    Fill a block with frames that each sweep slots no other frame
    touches, so every read is cold and evicts rather than hits a cache.
    """
    sender = pre.deploy_contract(code=APPROVE_ALL, balance=10**24)
    sweep_code = (
        sum(
            (
                Op.POP(
                    Op.SLOAD(
                        Op.ADD(Op.CALLDATALOAD(0), offset), key_warm=False
                    )
                )
                for offset in range(slots_per_frame)
            ),
            Bytecode(),
        )
        + Op.STOP
    )

    def frames(frame_count: int) -> List[Frame]:
        # A fresh contract per transaction, so no slot is read twice.
        sweeper = pre.deploy_contract(code=sweep_code)
        frame_list: List[Frame] = [
            Frame.verify(
                code=APPROVE_ALL, gas_limit_delta=0, state_gas_limit_delta=0
            )
        ]
        for index in range(len(frame_list), frame_count):
            frame_list.append(
                Frame.sender(
                    target=sweeper,
                    code=sweep_code,
                    data=(index * slots_per_frame).to_bytes(32, "big"),
                    warm=index > 1,
                    gas_limit_delta=0,
                    state_gas_limit_delta=0,
                )
            )
        return frame_list

    benchmark_test(
        pre=pre,
        tx=lambda: Transaction(
            sender=sender, nonce=1, frames=frames(Spec.MAX_FRAMES)
        ),
    )


@pytest.mark.repricing
@pytest.mark.parametrize(
    "rolled_back",
    [
        pytest.param(True, id="rolled_back"),
        pytest.param(False, id="kept"),
    ],
)
@pytest.mark.parametrize(
    "frames_used",
    [2, pytest.param(Spec.MAX_FRAMES, id="frames_max")],
)
def test_rolled_back_state_growth(
    benchmark_test: BenchmarkTestFiller,
    pre: Alloc,
    fork: Fork,
    gas_benchmark_value: int,
    rolled_back: bool,
    frames_used: int,
) -> None:
    """
    Fill a block with frames that create slots, then keep or revert.

    A reverted frame records no state gas, so the block's state
    dimension stays empty however many slots it wrote.
    """
    sender = pre.deploy_contract(code=APPROVE_ALL, balance=10**24)
    write = Op.SSTORE(
        0, 1, key_warm=False, original_value=0, current_value=0, new_value=1
    )
    writing_frames = frames_used - 1
    # Each transaction stays under the cap with both dimensions counted.
    tx_gas = even_transaction_gas(
        gas_benchmark_value,
        fork.transaction_gas_limit_cap() or gas_benchmark_value,
    )
    slots = tx_gas // write.gas_cost(fork) // writing_frames
    if slots == 0:
        pytest.skip("the gas value cannot fit a slot in every frame")
    # Frame data offsets the keys, so every frame creates its own slots.
    writer_code = sum(
        (
            Op.SSTORE(
                Op.ADD(Op.CALLDATALOAD(0), offset),
                1,
                key_warm=False,
                original_value=0,
                current_value=0,
                new_value=1,
            )
            for offset in range(slots)
        ),
        Bytecode(),
    ) + (Op.REVERT(0, 0) if rolled_back else Op.STOP)

    def frames(frame_count: int) -> List[Frame]:
        # A fresh contract per transaction, so kept slots are new ones.
        writer = pre.deploy_contract(code=writer_code)
        frame_list: List[Frame] = [
            Frame.verify(
                code=APPROVE_ALL, gas_limit_delta=0, state_gas_limit_delta=0
            )
        ]
        for index in range(len(frame_list), frame_count):
            frame_list.append(
                Frame.sender(
                    target=writer,
                    code=writer_code,
                    data=((index - 1) * slots).to_bytes(32, "big"),
                    # A reverting frame discards its accesses.
                    warm=not rolled_back and index > 1,
                    outcome=(
                        FrameOutcome.REVERT
                        if rolled_back
                        else FrameOutcome.SUCCESS
                    ),
                    gas_limit_delta=0,
                    state_gas_limit=writer_code.state_cost(fork),
                )
            )
        return frame_list

    benchmark_test(
        pre=pre,
        tx=lambda: Transaction(
            sender=sender, nonce=1, frames=frames(frames_used)
        ),
    )


@pytest.mark.repricing
@pytest.mark.parametrize("envelope_bytes", [0, 128 * 1024])
def test_signature_hash_reads(
    benchmark_test: BenchmarkTestFiller,
    pre: Alloc,
    fork: Fork,
    gas_benchmark_value: int,
    tx_gas_limit: int,
    envelope_bytes: int,
) -> None:
    """
    Fill a block with signature hash reads behind an envelope of
    `envelope_bytes`.

    The read price ignores the envelope, so a client deriving the hash
    per read pays its length per read; the empty envelope is the control.
    """
    sender = pre.deploy_contract(code=APPROVE_ALL, balance=10**24)
    read = Op.TXPARAM(Spec.TXPARAM_SIG_HASH)
    reader = ExtCallGenerator(attack_block=read).deploy_contracts(
        pre=pre, fork=fork
    )

    def frames(frame_gas: int) -> List[Frame]:
        return [
            # The signature hash commits to the envelope as frame data.
            Frame.verify(
                code=APPROVE_ALL,
                data=b"\xff" * envelope_bytes,
                gas_limit_delta=0,
                state_gas_limit_delta=0,
            ),
            Frame.default(
                target=reader,
                gas_limit=frame_gas,
                state_gas_limit=0,
                outcome=FrameOutcome.HALT,
            ),
        ]

    # Only the frame budget grows, so one probe large enough for the
    # execution dimension to bind measures the fixed overhead.
    payload_gas = even_transaction_gas(gas_benchmark_value, tx_gas_limit)
    probe_gas = payload_gas // 2
    probe = Transaction(
        sender=sender,
        nonce=0,
        frames=frames(probe_gas),
    ).resolve_frames(fork, pin_total_gas=False)
    overhead = probe.frame_settlement(fork).execution_gas - probe_gas
    frame_gas = payload_gas - overhead
    if frame_gas <= 0:
        pytest.skip("the envelope alone exceeds the benchmark gas value")
    copies = gas_benchmark_value // payload_gas

    benchmark_test(
        pre=pre,
        target_opcode=Op.TXPARAM,
        tx=Transaction(
            sender=sender,
            nonce=1,
            frames=frames(frame_gas),
        ),
        expected_opcode_count=copies
        * looped_opcode_count(Op.TXPARAM, read, frame_gas, fork),
    )


@pytest.mark.repricing
@pytest.mark.parametrize(
    "shape",
    ["ordinary_only", "with_frame_transaction", "all_frame_transactions"],
)
def test_frame_transaction_beside_ordinary_work(
    benchmark_test: BenchmarkTestFiller,
    pre: Alloc,
    fork: Fork,
    gas_benchmark_value: int,
    shape: str,
) -> None:
    """
    Fill a block with transactions that share no state: ordinary ones,
    the same behind one cheap frame transaction, or the same work sent as
    frame transactions, so a client that runs a block differently for a
    frame transaction shows it.
    """
    frame_tx = Transaction(
        sender=pre.deploy_contract(code=APPROVE_ALL, balance=10**24),
        nonce=1,
        frames=[
            Frame.verify(
                code=APPROVE_ALL, gas_limit_delta=0, state_gas_limit_delta=0
            ),
            Frame.sender(
                target=pre.deploy_contract(code=Op.STOP),
                code=Op.STOP,
                gas_limit_delta=0,
                state_gas_limit_delta=0,
            ),
        ],
    ).resolve_frames(fork, pin_total_gas=False)
    settlement = frame_tx.frame_settlement(fork)

    # Hash a word over and over, the number of times the call data says.
    counter = 32
    hasher = IteratingBytecode(
        setup=Op.MSTORE(
            counter,
            Op.CALLDATALOAD(0),
            old_memory_size=0,
            new_memory_size=counter + 32,
        ),
        iterating=While(
            body=Op.MSTORE(0, Op.SHA3(0, 32, data_size=32))
            + Op.MSTORE(counter, Op.SUB(Op.MLOAD(counter), 1)),
            condition=Op.MLOAD(counter),
        ),
    )
    # The ordinary work is the same in every shape: the frame
    # transaction's share of the block stays empty without it.
    ordinary_gas = gas_benchmark_value - settlement.block_header_gas_used()
    # At least four, so there is work to run side by side at any gas value.
    transaction_gas = min(
        ordinary_gas // 4,
        even_transaction_gas(
            ordinary_gas, fork.transaction_gas_limit_cap() or ordinary_gas
        ),
    )

    def calldata(iteration_count: int, start_iteration: int) -> bytes:
        del start_iteration
        return Hash(iteration_count)

    ordinary_txs: List[TransactionWithCost] = []
    for _ in range(ordinary_gas // transaction_gas):
        # Each has its own sender and contract, so none waits on another.
        (ordinary_tx,) = hasher.transactions_by_gas_limit(
            fork=fork,
            gas_limit=transaction_gas,
            sender=pre.fund_eoa(),
            to=pre.deploy_contract(code=hasher),
            calldata=calldata,
        )
        # The block's gas alone would pass a transaction that ran out
        # of gas, or two wrong counts that cancel out.
        ordinary_tx.expected_receipt = TransactionReceipt(
            status=1, gas_used=ordinary_tx.gas_cost
        )
        ordinary_txs.append(ordinary_tx)
    assert len(ordinary_txs) >= 4, "too little gas for the ordinary work"

    def as_frame_transaction(ordinary_tx: TransactionWithCost) -> Transaction:
        """Return the same call and iterations, made from a frame."""
        # The contract's code prices one pass, so the count prices the frame.
        work_gas = hasher.execution_gas_cost_by_iteration_count(
            fork=fork,
            iteration_count=int.from_bytes(ordinary_tx.data, "big"),
        )
        return Transaction(
            sender=pre.deploy_contract(code=APPROVE_ALL, balance=10**24),
            nonce=1,
            frames=[
                Frame.verify(
                    code=APPROVE_ALL,
                    gas_limit_delta=0,
                    state_gas_limit_delta=0,
                ),
                Frame.sender(
                    target=ordinary_tx.to,
                    data=ordinary_tx.data,
                    execution_gas=work_gas,
                    gas_limit_delta=0,
                    state_gas_limit_delta=0,
                ),
            ],
        ).resolve_frames(fork, pin_total_gas=False)

    assert len({tx.to for tx in ordinary_txs}) == len(ordinary_txs)
    ordinary_spent = sum(tx.gas_cost for tx in ordinary_txs)
    if shape == "ordinary_only":
        txs: List[Transaction] = [*ordinary_txs]
        expected_gas = ordinary_spent
    elif shape == "with_frame_transaction":
        txs = [frame_tx, *ordinary_txs]
        expected_gas = ordinary_spent + settlement.payer_gas_used()
    elif shape == "all_frame_transactions":
        txs = [as_frame_transaction(tx) for tx in ordinary_txs]
        expected_gas = sum(
            tx.frame_settlement(fork).payer_gas_used() for tx in txs
        )
    else:
        raise ValueError(shape)
    benchmark_test(
        pre=pre,
        blocks=[Block(txs=txs)],
        expected_benchmark_gas_used=expected_gas,
    )


@pytest.mark.repricing
@pytest.mark.parametrize("logs", [0, 2048])
def test_frames_behind_a_log_heavy_frame(
    benchmark_test: BenchmarkTestFiller,
    pre: Alloc,
    fork: Fork,
    gas_benchmark_value: int,
    logs: int,
) -> None:
    """
    Fill a block with cheap frames behind a frame that emits `logs`
    small logs, so a client that walks or copies the transaction's logs
    at every frame boundary does it once per cheap frame.
    """
    sender = pre.deploy_contract(code=APPROVE_ALL, balance=10**24)
    # One topic and no data: the smallest log that is not empty.
    emitter_code = Op.LOG1(0, 0, 0) * logs + Op.STOP
    emitter = pre.deploy_contract(code=emitter_code)
    stopper_code = Bytecode() + Op.STOP
    stopper = pre.deploy_contract(code=stopper_code)

    frames: List[Frame] = [
        Frame.verify(
            code=APPROVE_ALL, gas_limit_delta=0, state_gas_limit_delta=0
        ),
        Frame.sender(
            target=emitter,
            code=emitter_code,
            gas_limit_delta=0,
            state_gas_limit_delta=0,
        ),
    ]
    for index in range(len(frames), Spec.MAX_FRAMES):
        frames.append(
            Frame.sender(
                target=stopper,
                code=stopper_code,
                warm=index > 2,
                gas_limit_delta=0,
                state_gas_limit_delta=0,
            )
        )

    copies = gas_benchmark_value // (
        Transaction(
            sender=sender,
            nonce=1,
            frames=[frame.model_copy() for frame in frames],
        )
        .resolve_frames(fork, pin_total_gas=False)
        .frame_settlement(fork)
        .block_header_gas_used()
    )
    # Every frame but the approval ends on a stop, and one of them logs.
    if logs:
        target, per_transaction = Op.LOG1, logs
    else:
        target, per_transaction = Op.STOP, Spec.MAX_FRAMES - 1
    benchmark_test(
        pre=pre,
        target_opcode=target,
        tx=Transaction(sender=sender, nonce=1, frames=frames),
        expected_opcode_count=copies * per_transaction,
    )


def iterations_within(loop: IteratingBytecode, fork: Fork, gas: int) -> int:
    """Return the most iterations of `loop` that `gas` pays for."""

    def cost(iteration_count: int) -> int:
        return loop.execution_gas_cost_by_iteration_count(
            fork=fork, iteration_count=iteration_count
        )

    per_iteration = cost(2) - cost(1)
    iteration_count = (gas - cost(1)) // per_iteration + 1
    assert cost(iteration_count) <= gas < cost(iteration_count + 1)
    return iteration_count


@pytest.mark.repricing
@pytest.mark.parametrize(
    "context,unadmitted_tail",
    [
        pytest.param("sender_frame", False, id="sender_frame"),
        pytest.param("proof_frame", False, id="proof_frame"),
        pytest.param(
            "proof_frame", True, id="proof_frame_with_unadmitted_tail"
        ),
    ],
)
@pytest.mark.parametrize("work", ["hash_chain", "jumpdests"])
def test_contract_verifier_compute(
    benchmark_test: BenchmarkTestFiller,
    pre: Alloc,
    fork: Fork,
    gas_benchmark_value: int,
    tx_gas_limit: int,
    context: str,
    unadmitted_tail: bool,
    work: str,
) -> None:
    """
    Fill a block with one loop run as the contract verifier of a proof
    frame, in the pure context, or by a sender frame as the control. The
    tail is an instruction the pure context does not admit, placed where
    the loop never reaches it.
    """
    sender = pre.deploy_contract(code=APPROVE_ALL, balance=10**24)
    # The first word of the input is the iteration count and the second
    # seeds the work, so no two transactions repeat it.
    counter = 32
    setup = Op.MSTORE(
        counter,
        Op.CALLDATALOAD(0),
        old_memory_size=0,
        new_memory_size=counter + 32,
    ) + Op.MSTORE(0, Op.CALLDATALOAD(32))
    if work == "hash_chain":
        target = Op.SHA3
        body = Op.MSTORE(0, Op.SHA3(0, 32, data_size=32))
    elif work == "jumpdests":
        target = Op.JUMPDEST
        body = Op.JUMPDEST * 512
    else:
        raise ValueError(work)
    loop = IteratingBytecode(
        setup=setup,
        iterating=While(
            body=body + Op.MSTORE(counter, Op.SUB(Op.MLOAD(counter), 1)),
            condition=Op.MLOAD(counter),
        ),
        cleanup=Op.STOP,
    )
    verifier = pre.deploy_contract(
        code=loop + Op.SLOAD if unadmitted_tail else loop
    )

    def transaction(iteration_count: int, seed: int) -> Transaction:
        approval = Frame.verify(
            code=APPROVE_ALL, gas_limit_delta=0, state_gas_limit_delta=0
        )
        # The loop's code prices one pass, so the count prices the frame.
        work_gas = loop.execution_gas_cost_by_iteration_count(
            fork=fork, iteration_count=iteration_count
        )
        if context == "proof_frame":
            # Proof frames lead a transaction.
            frames = [
                Frame.proof(
                    target=verifier,
                    key=Hash(iteration_count),
                    msg=Hash(seed),
                    proof=b"",
                    execution_gas=work_gas,
                    gas_limit_delta=0,
                ),
                approval,
            ]
        elif context == "sender_frame":
            frames = [
                approval,
                Frame.sender(
                    target=verifier,
                    data=Hash(iteration_count) + Hash(seed),
                    execution_gas=work_gas,
                    gas_limit_delta=0,
                    state_gas_limit_delta=0,
                ),
            ]
        else:
            raise ValueError(context)
        return Transaction(sender=sender, nonce=1, frames=frames)

    def block_gas(iteration_count: int) -> int:
        return (
            transaction(iteration_count, 1)
            .resolve_frames(fork, pin_total_gas=False)
            .frame_settlement(fork)
            .block_gas_used()
        )

    # Only the loop grows, so one probe large enough for the execution
    # dimension to bind measures the fixed overhead.
    payload_gas = even_transaction_gas(gas_benchmark_value, tx_gas_limit)
    probe = iterations_within(loop, fork, payload_gas // 2)
    overhead = block_gas(probe) - loop.execution_gas_cost_by_iteration_count(
        fork=fork, iteration_count=probe
    )
    iteration_count = iterations_within(loop, fork, payload_gas - overhead)
    # The count is part of the input, whose bytes are priced by value.
    while block_gas(iteration_count) > payload_gas:
        iteration_count -= 1

    seeds = itertools.count(1)
    benchmark_test(
        pre=pre,
        target_opcode=target,
        tx=lambda: transaction(iteration_count, next(seeds)),
        expected_opcode_count=(gas_benchmark_value // payload_gas)
        * iteration_count
        * sum(op == target for op in body.opcode_list),
    )


@pytest.mark.repricing
@pytest.mark.parametrize(
    "verifier_code",
    ["one_instruction", "max_size", "max_size_jumping_to_its_end"],
)
def test_proof_frames_to_a_large_verifier(
    benchmark_test: BenchmarkTestFiller,
    pre: Alloc,
    fork: Fork,
    gas_benchmark_value: int,
    verifier_code: str,
) -> None:
    """
    Fill a block with proof frames whose contract verifier stops within
    a few instructions, where the verifier's code is one instruction or
    the largest a contract can hold, so a client that loads, scans or
    analyzes the verifier's code for every proof frame does it once per
    cheap frame.
    """
    sender = pre.deploy_contract(code=APPROVE_ALL, balance=10**24)
    size = fork.max_code_size()
    if verifier_code == "one_instruction":
        ran = Bytecode() + Op.STOP
        deployed = ran
    elif verifier_code == "max_size":
        ran = Bytecode() + Op.STOP
        deployed = ran + Op.JUMPDEST * (size - len(ran))
    elif verifier_code == "max_size_jumping_to_its_end":
        # The jump lands on the last jump destination of the code, so
        # checking it takes the analysis of the whole code.
        jump = Op.JUMP(size - 2)
        ran = jump + Op.JUMPDEST + Op.STOP
        deployed = jump + Op.JUMPDEST * (size - len(jump) - 1) + Op.STOP
    else:
        raise ValueError(verifier_code)
    assert len(deployed) == (1 if verifier_code == "one_instruction" else size)
    verifier = pre.deploy_contract(code=deployed)

    # Proof frames lead the frame list; the one frame left approves.
    frames: List[Frame] = [
        Frame.proof(
            target=verifier,
            key=Hash(index + 1),
            msg=DIGEST,
            proof=b"",
            code=ran,
            gas_limit_delta=0,
        )
        for index in range(Spec.MAX_FRAMES - 1)
    ]
    frames.append(
        Frame.verify(
            code=APPROVE_ALL, gas_limit_delta=0, state_gas_limit_delta=0
        )
    )

    copies = gas_benchmark_value // (
        Transaction(
            sender=sender,
            nonce=1,
            frames=[frame.model_copy() for frame in frames],
        )
        .resolve_frames(fork, pin_total_gas=False)
        .frame_settlement(fork)
        .block_header_gas_used()
    )
    # Every verifier ends on its stop.
    benchmark_test(
        pre=pre,
        target_opcode=Op.STOP,
        tx=Transaction(sender=sender, nonce=1, frames=frames),
        expected_opcode_count=copies * (Spec.MAX_FRAMES - 1),
    )
