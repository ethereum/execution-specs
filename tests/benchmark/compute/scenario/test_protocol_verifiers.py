"""
Benchmark the native verification of the
[EIP-8141](https://eips.ethereum.org/EIPS/eip-8141) protocol verifiers.

A native block sends its proof frames to a protocol verifier, which
checks them. Its control sends the same frames to a contract whose code
is `STOP`, which accepts them unchecked, so the two blocks differ only in
who checks the proofs.
"""

from typing import List

import pytest
from execution_testing import (
    Address,
    Alloc,
    BenchmarkTestFiller,
    Fork,
    Frame,
    Op,
)

from tests.benchmark.helper.proof_frames import (
    MAX_PROOF_FRAMES,
    ProofTransactions,
)
from tests.bogota.eip8141_frame_transactions.spec import ref_spec_8141

REFERENCE_SPEC_GIT_PATH = ref_spec_8141.git_path
REFERENCE_SPEC_VERSION = ref_spec_8141.version

pytestmark = pytest.mark.valid_from("Bogota")


@pytest.mark.repricing
@pytest.mark.with_all_protocol_verifiers
@pytest.mark.parametrize("arm", ["native_fresh", "native_repeated", "control"])
@pytest.mark.parametrize(
    "batch_size",
    [1, 16, pytest.param(MAX_PROOF_FRAMES, id="batch_size_max")],
)
def test_protocol_verifier_proofs(
    benchmark_test: BenchmarkTestFiller,
    pre: Alloc,
    fork: Fork,
    protocol_verifier: Address,
    arm: str,
    batch_size: int,
) -> None:
    """
    Fill a block with transactions of `batch_size` proof frames each, or
    the most the transaction gas limit cap allows if that is fewer.
    """
    transactions = ProofTransactions(pre, protocol_verifier)
    # Deployed in every arm, so the arms start from the same state.
    accepting_verifier = pre.deploy_contract(code=Op.STOP)
    # The data floor of a full batch of leanSPHINCS proofs is above the
    # cap, so no block could include it. Only the largest batch shrinks.
    if batch_size == MAX_PROOF_FRAMES:
        batch_size = transactions.most_proofs(fork)
        assert batch_size > 16, "the largest batch is no larger than 16"

    def fresh_proofs() -> List[Frame]:
        return [transactions.proof() for _ in range(batch_size)]

    if arm == "native_fresh":
        benchmark_test(pre=pre, tx=lambda: transactions.build(fresh_proofs()))
    elif arm == "native_repeated":
        # Every transaction carries the same proofs, which shows whether
        # a client caches verification results.
        benchmark_test(pre=pre, tx=transactions.build(fresh_proofs()))
    elif arm == "control":
        # The native arm's frames, proof for proof, sent to a verifier
        # that does not check them: claims, proofs and budgets, and so
        # gas and length, stay the same.
        benchmark_test(
            pre=pre,
            tx=lambda: transactions.build(
                [
                    proof.model_copy(update={"target": accepting_verifier})
                    for proof in fresh_proofs()
                ]
            ),
        )
    else:
        raise ValueError(f"unknown arm: {arm}")
