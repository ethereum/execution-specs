"""
Transaction hash tests for
[EIP-8141: Frame Transaction](https://eips.ethereum.org/EIPS/eip-8141).

A frame transaction is identified by
`keccak256(0x06 || rlp([sig_hash, witness_hash]))`, where `witness_hash`
is the keccak256 digest of the concatenated keccak256 digests of its
proofs, in frame order. The canonical signature hash elides an
uncommitted proof to its length, so the identifying hash alone tells
apart two transactions that differ in such a proof.

EIP-8250 extends the frame transaction envelope with `nonce_keys`, so
the official hash vector tests live in
`tests/bogota/eip8250_keyed_nonces/test_transaction_hash.py`.
"""

from typing import List

import pytest
from execution_testing import (
    Alloc,
    Frame,
    Hash,
    Transaction,
    TransactionTestFiller,
)

from .spec import Spec, ref_spec_8141

REFERENCE_SPEC_GIT_PATH = ref_spec_8141.git_path
REFERENCE_SPEC_VERSION = ref_spec_8141.version

pytestmark = pytest.mark.valid_from("Bogota")

COMMITTED_KEY = 1
"""Claim key of the committed proof frame."""

UNCOMMITTED_KEY = 2
"""Claim key of the uncommitted proof frames."""

PROOFS = [bytes([byte]) * 4 for byte in (1, 2, 3)]
"""Three proofs of one length."""


@pytest.mark.parametrize(
    "variant,same_signature_hash",
    [
        pytest.param(
            "uncommitted_proof_replaced",
            True,
            id="uncommitted_proof_replaced",
        ),
        pytest.param(
            "uncommitted_proofs_swapped",
            True,
            id="uncommitted_proofs_swapped",
        ),
        pytest.param(
            "committed_proof_replaced", False, id="committed_proof_replaced"
        ),
        pytest.param("proof_frame_repeated", False, id="proof_frame_repeated"),
    ],
)
def test_transaction_hash_covers_proofs(
    transaction_test: TransactionTestFiller,
    pre: Alloc,
    variant: str,
    same_signature_hash: bool,
) -> None:
    """
    Identify a transaction by a hash that covers every proof, in frame
    order: it differs from that of the same transaction with one proof
    replaced, two proofs swapped, or a proof frame repeated.

    The canonical signature hash elides an uncommitted proof to its
    length, so replacing such a proof, or swapping two of them under one
    claim, leaves that hash as it was: there only the witness tells the
    two transactions apart.
    """
    sender = pre.fund_eoa()
    verifier = pre.fund_eoa(amount=0)

    def proof_frame(key: int, proof: bytes) -> Frame:
        return Frame.proof(
            key=Hash(key),
            msg=Hash(1),
            proof=proof,
            target=verifier,
            commit=key == COMMITTED_KEY,
        )

    def build(proof_frames: List[Frame]) -> Transaction:
        return Transaction(
            sender=sender,
            nonce=0,
            frames=[
                *proof_frames,
                Frame.verify(),
                Frame.sender(target=Spec.ENTRY_POINT),
            ],
        )

    committed = proof_frame(COMMITTED_KEY, PROOFS[0])
    uncommitted = [
        proof_frame(UNCOMMITTED_KEY, PROOFS[0]),
        proof_frame(UNCOMMITTED_KEY, PROOFS[1]),
    ]
    if variant == "uncommitted_proof_replaced":
        proof_frames = [
            committed,
            uncommitted[0],
            proof_frame(UNCOMMITTED_KEY, PROOFS[2]),
        ]
    elif variant == "uncommitted_proofs_swapped":
        proof_frames = [committed, uncommitted[1], uncommitted[0]]
    elif variant == "committed_proof_replaced":
        proof_frames = [proof_frame(COMMITTED_KEY, PROOFS[1]), *uncommitted]
    elif variant == "proof_frame_repeated":
        proof_frames = [committed, *uncommitted, uncommitted[1]]
    else:
        raise ValueError(f"unknown variant: {variant}")

    original = build([committed, *uncommitted])
    tx = build(proof_frames)
    signature_hash = tx.rlp_signing_bytes().keccak256()
    original_signature_hash = original.rlp_signing_bytes().keccak256()
    assert (signature_hash == original_signature_hash) is same_signature_hash
    assert tx.hash != original.hash
    # The hash is not that of the transaction's encoding.
    assert tx.hash != tx.with_signature_and_sender().rlp().keccak256()

    transaction_test(pre=pre, tx=tx)
