"""
Benchmark the native verification of the
[EIP-8141](https://eips.ethereum.org/EIPS/eip-8141) protocol verifiers.

A native block sends its proof frames to a protocol verifier, which
checks them. Its control sends the same frames to a contract whose code
is `STOP`, which accepts them unchecked, so the two blocks differ only in
who checks the proofs.
"""

import pytest
from execution_testing import (
    Address,
    Alloc,
    BenchmarkTestFiller,
    Fork,
    Op,
    Transaction,
)

from tests.benchmark.helper.proof_frames import ProofTransactions
from tests.bogota.eip8141_frame_transactions.spec import ref_spec_8141

REFERENCE_SPEC_GIT_PATH = ref_spec_8141.git_path
REFERENCE_SPEC_VERSION = ref_spec_8141.version

pytestmark = pytest.mark.valid_from("Bogota")


@pytest.mark.repricing
@pytest.mark.with_all_protocol_verifiers
@pytest.mark.parametrize(
    "native,fresh",
    [
        pytest.param(True, True, id="native_fresh"),
        pytest.param(True, False, id="native_repeated"),
        pytest.param(False, True, id="control"),
    ],
)
@pytest.mark.parametrize(
    "batch_size",
    [1, 16, pytest.param(None, id="batch_size_max")],
)
def test_protocol_verifier_proofs(
    benchmark_test: BenchmarkTestFiller,
    pre: Alloc,
    fork: Fork,
    protocol_verifier: Address,
    native: bool,
    fresh: bool,
    batch_size: int | None,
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
    if batch_size is None:
        batch_size = transactions.most_proofs(fork)
        assert batch_size > 16, "the largest batch is no larger than 16"

    def next_transaction() -> Transaction:
        proofs = [transactions.proof() for _ in range(batch_size)]
        if not native:
            # The same proofs, sent to a verifier that does not check them.
            proofs = [
                proof.model_copy(update={"target": accepting_verifier})
                for proof in proofs
            ]
        return transactions.build(proofs)

    # A function builds new proofs for every transaction, while a single
    # transaction is copied, so every copy carries the same proofs.
    benchmark_test(
        pre=pre, tx=next_transaction if fresh else next_transaction()
    )
