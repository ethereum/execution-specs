"""
Benchmark transaction context instructions.

Supported Opcodes:
- ORIGIN
- GASPRICE
- BLOBHASH
- TXPARAM
- FRAMEPARAM
- FRAMEDATALOAD
- SIGPARAM
- TXTRACE
"""

import math
from typing import List

import pytest
from execution_testing import (
    Alloc,
    BenchmarkTestFiller,
    Block,
    Bytecode,
    ExtCallGenerator,
    Fork,
    JumpLoopGenerator,
    Op,
    TransactionType,
    add_kzg_version,
)

from tests.benchmark.helper.transactions import attack_frame_transactions
from tests.bogota.eip7906_transaction_assertions.spec import (
    Spec as AssertionsSpec,
)
from tests.bogota.eip8141_frame_transactions.helpers import (
    FrameCase,
    FrameTransaction,
    Outcome,
    sender_frame,
    verify_frame,
)
from tests.bogota.eip8141_frame_transactions.spec import Spec as FramesSpec
from tests.cancun.eip4844_blobs.spec import Spec as BlobsSpec


@pytest.mark.repricing
@pytest.mark.parametrize(
    "opcode",
    [
        Op.ORIGIN,
        Op.GASPRICE,
    ],
)
def test_call_frame_context_ops(
    benchmark_test: BenchmarkTestFiller,
    opcode: Op,
) -> None:
    """Benchmark call zero-parameter instructions."""
    benchmark_test(
        target_opcode=opcode,
        code_generator=ExtCallGenerator(attack_block=opcode),
    )


@pytest.mark.repricing
@pytest.mark.execute(
    pytest.mark.skip(reason="type 3 tx not supported in execute")
)
@pytest.mark.parametrize(
    "blob_present",
    [
        pytest.param(0, id="no_blobs"),
        pytest.param(1, id="one_blob"),
    ],
)
def test_blobhash(
    fork: Fork,
    benchmark_test: BenchmarkTestFiller,
    blob_present: int,
    fixed_opcode_count: int | None,
    gas_benchmark_value: int,
) -> None:
    """Benchmark BLOBHASH instruction."""
    tx_kwargs: dict = {}
    if blob_present:
        cap = fork.transaction_gas_limit_cap()
        if fixed_opcode_count is None and cap is not None:
            # Check if blob tx splits would exceed block blob limit
            required_splits = math.ceil(gas_benchmark_value / cap)
            max_blobs = fork.max_blobs_per_block()
            if required_splits > max_blobs:
                pytest.skip(
                    f"Blob tx needs {required_splits} splits but fork allows "
                    f"{max_blobs} blobs/block"
                )
        tx_kwargs = {
            "ty": TransactionType.BLOB_TRANSACTION,
            "max_fee_per_blob_gas": fork.min_base_fee_per_blob_gas(),
            "blob_versioned_hashes": add_kzg_version(
                [i.to_bytes(32, "big") for i in range(blob_present)],
                BlobsSpec.BLOB_COMMITMENT_VERSION_KZG,
            ),
        }

    benchmark_test(
        target_opcode=Op.BLOBHASH,
        code_generator=ExtCallGenerator(
            attack_block=Op.BLOBHASH(Op.PUSH0),
            tx_kwargs=tx_kwargs,
        ),
    )


@pytest.mark.valid_from("Bogota")
@pytest.mark.parametrize(
    "opcode,operands",
    [
        pytest.param(Op.TXPARAM, [FramesSpec.TXPARAM_SENDER], id="txparam"),
        pytest.param(
            Op.FRAMEPARAM, [0, FramesSpec.FRAMEPARAM_MODE], id="frameparam"
        ),
        pytest.param(Op.FRAMEDATALOAD, [0, 0], id="framedataload"),
        pytest.param(
            Op.SIGPARAM, [0, FramesSpec.SIGPARAM_SCHEME], id="sigparam"
        ),
    ],
)
def test_frame_introspection(
    benchmark_test: BenchmarkTestFiller,
    pre: Alloc,
    fork: Fork,
    gas_benchmark_value: int,
    opcode: Op,
    operands: List[int],
) -> None:
    """Benchmark a frame introspection instruction in a `SENDER` frame."""
    attack = JumpLoopGenerator(
        attack_block=Op.POP(opcode(*operands))
    ).deploy_contracts(pre=pre, fork=fork)
    sender = pre.fund_eoa()

    def build_transaction(nonce: int, attack_gas: int) -> FrameTransaction:
        return FrameTransaction.build(
            fork=fork,
            sender=sender,
            nonce=nonce,
            frames=[
                verify_frame(gas_limit_delta=0),
                sender_frame(
                    target=attack,
                    gas_limit=attack_gas,
                    outcome=Outcome.HALT,
                ),
            ],
        )

    transactions = attack_frame_transactions(
        fork, gas_benchmark_value, build_transaction
    )
    benchmark_test(
        target_opcode=opcode,
        pre=pre,
        blocks=[Block(txs=transactions)],
        expected_benchmark_gas_used=sum(
            tx.payer_gas_used() for tx in transactions
        ),
    )


@pytest.mark.valid_from("Bogota")
@pytest.mark.parametrize(
    "param,index",
    [
        pytest.param(AssertionsSpec.TXTRACE_SLOTS_CHANGED, 0, id="count"),
        pytest.param(AssertionsSpec.TXTRACE_SLOT_AFTER, 63, id="entry"),
    ],
)
def test_txtrace(
    benchmark_test: BenchmarkTestFiller,
    pre: Alloc,
    fork: Fork,
    gas_benchmark_value: int,
    param: int,
    index: int,
) -> None:
    """
    Benchmark TXTRACE in an `ASSERT` frame after a body frame changes
    storage slots.
    """
    changed_slots = 64
    body_code = Bytecode()
    for slot in range(changed_slots):
        body_code += Op.SSTORE(
            slot, 2, key_warm=False, original_value=1, new_value=2
        )
    body = pre.deploy_contract(
        code=body_code,
        storage={slot: 1 for slot in range(changed_slots)},
    )
    attack = JumpLoopGenerator(
        attack_block=Op.POP(Op.TXTRACE(param, index))
    ).deploy_contracts(pre=pre, fork=fork)
    sender = pre.fund_eoa()

    def build_transaction(nonce: int, attack_gas: int) -> FrameTransaction:
        return FrameTransaction.build(
            fork=fork,
            sender=sender,
            nonce=nonce,
            frames=[
                verify_frame(gas_limit_delta=0),
                sender_frame(target=body, code=body_code, gas_limit_delta=0),
                FrameCase(
                    mode=AssertionsSpec.MODE_ASSERT,
                    target=attack,
                    gas_limit=attack_gas,
                    outcome=Outcome.HALT,
                ),
            ],
        )

    transactions = attack_frame_transactions(
        fork, gas_benchmark_value, build_transaction
    )
    benchmark_test(
        target_opcode=Op.TXTRACE,
        pre=pre,
        blocks=[Block(txs=transactions)],
        expected_benchmark_gas_used=sum(
            tx.payer_gas_used() for tx in transactions
        ),
    )
