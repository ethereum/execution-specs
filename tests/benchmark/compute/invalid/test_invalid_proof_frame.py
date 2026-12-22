"""
Benchmark blocks rejected for an
[EIP-8141](https://eips.ethereum.org/EIPS/eip-8141) proof frame whose
claim does not hold.

A failing proof frame invalidates its transaction, and with it the
block, so no valid block can hold one.
"""

import pytest
from execution_testing import (
    Address,
    Alloc,
    BenchmarkTestFiller,
    Block,
    Fork,
    Frame,
    TransactionException,
)

from tests.benchmark.helper.proof_frames import ProofTransactions
from tests.bogota.eip8141_frame_transactions.spec import ref_spec_8141

REFERENCE_SPEC_GIT_PATH = ref_spec_8141.git_path
REFERENCE_SPEC_VERSION = ref_spec_8141.version

pytestmark = [
    pytest.mark.valid_from("Bogota"),
    pytest.mark.exception_test,
]


@pytest.mark.with_all_protocol_verifiers
@pytest.mark.parametrize("failure", ["wrong_length", "corrupted_proof"])
def test_invalid_last_proof(
    benchmark_test: BenchmarkTestFiller,
    pre: Alloc,
    fork: Fork,
    gas_benchmark_value: int,
    protocol_verifier: Address,
    failure: str,
) -> None:
    """
    Benchmark a block of valid proof frames whose last proof fails, so a
    client verifies every other proof before it rejects the block.
    """
    transactions = ProofTransactions(pre, protocol_verifier)
    batch_size = transactions.most_proofs(fork)
    error = TransactionException.TYPE_6_INVALID_FRAME_EXECUTION

    signer, msg = transactions.signer(), transactions.fresh_hash()
    proof = signer.sign_message(msg)
    if failure == "wrong_length":
        # Rejected on its length, before any cryptography.
        bad_proof = Frame.proof(signer, msg=msg, proof=proof + b"\x00")
    elif failure == "corrupted_proof":
        # Well formed, so rejected only once verified in full.
        bad_proof = Frame.proof(
            signer, msg=msg, proof=proof[:-1] + bytes([proof[-1] ^ 0xFF])
        )
    else:
        raise ValueError(f"unknown failure: {failure}")

    def proofs(proof_count: int) -> list[Frame]:
        return [transactions.proof() for _ in range(proof_count)]

    first = transactions.build(proofs(batch_size)).resolve_frames(
        fork, pin_total_gas=False
    )
    tx_gas = first.frame_settlement(fork).block_header_gas_used()
    tx_count = gas_benchmark_value // tx_gas
    if tx_count == 0:
        pytest.skip("the failing transaction exceeds the benchmark gas value")

    txs = ([first] if tx_count > 1 else []) + [
        transactions.build(proofs(batch_size), nonce=nonce).resolve_frames(
            fork, pin_total_gas=False
        )
        for nonce in range(2, tx_count)
    ]
    txs.append(
        transactions.build(
            [*proofs(batch_size - 1), bad_proof], nonce=tx_count, error=error
        ).resolve_frames(fork)
    )

    benchmark_test(
        pre=pre,
        post={},
        blocks=[Block(txs=txs, exception=error)],
        # The block is rejected, so there is no gas used to check.
        skip_gas_used_validation=True,
    )
