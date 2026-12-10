"""
Transaction hash tests for
[EIP-8141: Frame Transaction](https://eips.ethereum.org/EIPS/eip-8141).

A frame transaction is identified by `keccak256(0x06 || root)`, with
`root` the hash tree root of the transaction, which covers its proofs.
The canonical signature hash covers only the payload, which holds each
proof's length, so the identifying hash alone tells apart two
transactions that differ only in a proof.
"""

from hashlib import sha256
from typing import Dict, List

import pytest
from execution_testing import (
    EOA,
    Address,
    Alloc,
    Bytes,
    Frame,
    Hash,
    Transaction,
    TransactionTestFiller,
)

from .helpers import load_transaction_hash_vectors
from .spec import Spec, ref_spec_8141

REFERENCE_SPEC_GIT_PATH = ref_spec_8141.git_path
REFERENCE_SPEC_VERSION = ref_spec_8141.version

pytestmark = pytest.mark.valid_from("Bogota")

HASH_VECTORS = load_transaction_hash_vectors()
"""The transaction hash vectors, by name."""

VECTOR_VERIFIER = Address(0x2222222222222222222222222222222222222222)
"""Verifier the proof frames of the vectors name."""

VECTOR_BLOB_HASH = Hash(
    0x010657F37554C781402A22917DEE2F75DEF7AB966D7B770905398EBA3C444014
)
"""Blob versioned hash the vectors with two proof frames carry."""


def vector_proof(*, key: int, msg: int, proof: bytes) -> Frame:
    """Return a proof frame as the vectors budget it."""
    return Frame.proof(
        key=Hash(key),
        msg=Hash(msg),
        proof=proof,
        target=VECTOR_VERIFIER,
        gas_limit=8_000,
    )


VECTOR_PROOF_FRAMES: Dict[str, List[Frame]] = {
    "no-proofs": [],
    "empty-proof": [vector_proof(key=1, msg=0, proof=b"")],
    "mixed": [
        vector_proof(key=1, msg=0, proof=b"\x00\x01"),
        vector_proof(key=2, msg=3, proof=b"\x00\x02"),
    ],
    "replace-sighash-proof": [
        vector_proof(key=1, msg=0, proof=b"\x00\x02"),
        vector_proof(key=2, msg=3, proof=b"\x00\x02"),
    ],
    "replace-explicit-proof": [
        vector_proof(key=1, msg=0, proof=b"\x00\x01"),
        vector_proof(key=2, msg=3, proof=b"\x00\x01"),
    ],
}
"""The proof frames of each vector, which is all the vectors differ in."""


def vector_transaction(name: str) -> Transaction:
    """Return the transaction of the vector `name`, built from its fields."""
    proof_frames = VECTOR_PROOF_FRAMES[name]
    return Transaction(
        chain_id=1,
        nonce=7,
        sender=EOA(Address(0x1111111111111111111111111111111111111111)),
        max_fee=10**18,
        max_priority_fee_per_gas=10**9,
        blob_versioned_hashes=(
            [VECTOR_BLOB_HASH] if len(proof_frames) == 2 else []
        ),
        frames=[
            *proof_frames,
            Frame.verify(
                gas_limit=80_000,
                state_gas_limit=0,
                data=Bytes("0x12345678"),
            ),
            Frame.sender(
                target=Address(0x3333333333333333333333333333333333333333),
                gas_limit=30_000,
                state_gas_limit=0,
                data=Bytes("0x0080ff"),
            ),
        ],
    )


@pytest.mark.parametrize("name", VECTOR_PROOF_FRAMES)
def test_transaction_hash_vectors(
    transaction_test: TransactionTestFiller,
    name: str,
) -> None:
    """
    Identify each transaction of the EIP's hash vectors by the hash the
    vector gives for it.
    """
    vector = HASH_VECTORS[name]
    tx = vector_transaction(name)

    # The transaction built from the vector's fields is the vector's.
    assert tx.with_signature_and_sender().rlp() == vector.raw_transaction
    ssz = tx.to_ssz()
    assert ssz.payload.hash_tree_root() == vector.payload_root
    assert ssz.proofs.hash_tree_root() == vector.proofs_root
    assert [proof.hash_tree_root() for proof in ssz.proofs] == (
        vector.proof_roots
    )
    assert ssz.hash_tree_root() == vector.tx_root
    assert tx.signature_hash == vector.sig_hash
    assert tx.hash == vector.tx_hash
    if vector.partial is not None:
        # A partial transaction gives the signing preimage, and each proof
        # by its root or by its bytes.
        preimage = vector.partial.signing_preimage
        assert preimage[:32] == vector.payload_root
        assert Hash(sha256(preimage).digest()) == tx.signature_hash
        for proof_input, proof in zip(
            vector.partial.proof_inputs, ssz.proofs, strict=True
        ):
            if proof_input.root is not None:
                assert proof_input.root == proof.hash_tree_root()
            else:
                assert proof_input.proof == bytes(proof)

    transaction_test(tx=tx)


PROOFS = [bytes([byte]) * 4 for byte in (1, 2, 3)]
"""Three proofs of one length."""


@pytest.mark.parametrize(
    "variant,same_signature_hash",
    [
        pytest.param("proof_replaced", True, id="proof_replaced"),
        pytest.param("proofs_swapped", True, id="proofs_swapped"),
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

    The canonical signature hash covers only each proof's length, so
    replacing a proof, or swapping two of them under one claim, leaves
    that hash as it was: there only the transaction's root tells the two
    transactions apart.
    """
    sender = pre.fund_eoa()
    verifier = pre.fund_eoa(amount=0)

    def proof_frame(proof: bytes) -> Frame:
        return Frame.proof(
            key=Hash(1), msg=Hash(1), proof=proof, target=verifier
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

    original_frames = [proof_frame(PROOFS[0]), proof_frame(PROOFS[1])]
    if variant == "proof_replaced":
        proof_frames = [original_frames[0], proof_frame(PROOFS[2])]
    elif variant == "proofs_swapped":
        proof_frames = [original_frames[1], original_frames[0]]
    elif variant == "proof_frame_repeated":
        proof_frames = [*original_frames, original_frames[1]]
    else:
        raise ValueError(f"unknown variant: {variant}")

    original = build(original_frames)
    tx = build(proof_frames)
    signature_hash = tx.signature_hash
    original_signature_hash = original.signature_hash
    assert (signature_hash == original_signature_hash) is same_signature_hash
    assert tx.hash != original.hash
    # The hash is not that of the transaction's encoding.
    assert tx.hash != tx.with_signature_and_sender().rlp().keccak256()

    transaction_test(pre=pre, tx=tx)
