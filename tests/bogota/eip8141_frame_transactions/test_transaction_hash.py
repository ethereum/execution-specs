"""
Transaction hash tests for
[EIP-8141: Frame Transaction](https://eips.ethereum.org/EIPS/eip-8141).

A frame transaction is identified by
`keccak256(0x06 || rlp([sig_hash, witness_hash]))`, where `witness_hash`
is the keccak256 digest of the concatenated keccak256 digests of its
proofs, in frame order. The canonical signature hash elides an
uncommitted proof to its length, so the identifying hash alone tells
apart two transactions that differ in such a proof.
"""

import json
from pathlib import Path
from typing import Dict, List

import pytest
from execution_testing import (
    EOA,
    Address,
    Alloc,
    Bytes,
    Fork,
    Frame,
    Hash,
    Transaction,
    TransactionTestFiller,
)

from .spec import Spec, ref_spec_8141

REFERENCE_SPEC_GIT_PATH = ref_spec_8141.git_path
REFERENCE_SPEC_VERSION = ref_spec_8141.version

pytestmark = pytest.mark.valid_from("Bogota")

HASH_VECTORS = {
    vector["name"]: vector
    for vector in json.loads(
        (Path(__file__).parent / "transaction_hash_vectors.json").read_text()
    )
}
"""
The EIP's transaction hash vectors, by name: a copy of its
`assets/eip-8141/transaction-hash-vectors.json`.
"""

VECTOR_VERIFIER = Address(0x2222222222222222222222222222222222222222)
"""Verifier the proof frames of the vectors name."""

VECTOR_BLOB_HASH = Hash(
    0x010657F37554C781402A22917DEE2F75DEF7AB966D7B770905398EBA3C444014
)
"""Blob versioned hash the vectors with two proof frames carry."""


def vector_proof(
    key: int, msg: int, proof: bytes, commit: bool = False
) -> Frame:
    """Return a proof frame as the vectors budget it."""
    return Frame.proof(
        key=Hash(key),
        msg=Hash(msg),
        proof=proof,
        target=VECTOR_VERIFIER,
        gas_limit=8_000,
        commit=commit,
    )


VECTOR_PROOF_FRAMES: Dict[str, List[Frame]] = {
    "no-proofs": [],
    "empty-proof": [vector_proof(1, 0, b"")],
    "mixed": [
        vector_proof(1, 0, b"\x00\x01"),
        vector_proof(2, 3, b"\x00\x02", commit=True),
    ],
    "replace-uncommitted": [
        vector_proof(1, 0, b"\x00\x02"),
        vector_proof(2, 3, b"\x00\x02", commit=True),
    ],
    "replace-committed": [
        vector_proof(1, 0, b"\x00\x01"),
        vector_proof(2, 3, b"\x00\x01", commit=True),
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
    fork: Fork,
    name: str,
) -> None:
    """
    Identify each transaction of the EIP's hash vectors by the hash the
    vector gives for it.
    """
    if fork.is_eip_enabled(8250):
        pytest.skip(
            "the vectors encode a single nonce, which EIP-8250 replaces "
            "with `nonce_keys` and `nonce_seq`"
        )
    vector = HASH_VECTORS[name]
    tx = vector_transaction(name)

    # The transaction built from the vector's fields is the vector's.
    assert tx.with_signature_and_sender().rlp() == Bytes(
        vector["rawTransaction"]
    )
    assert tx.rlp_signing_bytes().keccak256() == Hash(vector["sigHash"])
    assert tx.hash == Hash(vector["txHash"])

    transaction_test(tx=tx)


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
