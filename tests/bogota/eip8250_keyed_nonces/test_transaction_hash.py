"""
Transaction hash vector tests for
[EIP-8250: Keyed Nonces for Frame Transactions](https://eips.ethereum.org/EIPS/eip-8250).

EIP-8250 replaces `nonce` with `nonce_keys` and `nonce_seq` in the
EIP-8141 frame transaction envelope and canonical signature hash
preimage. Each vector in `transaction_hash_vectors.json` pins the wire
encoding, canonical signature hash, per-proof digests, witness hash and
identifying transaction hash.
"""

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List

import pytest
from ethereum_rlp import rlp
from execution_testing import (
    EOA,
    Address,
    Bytes,
    Frame,
    FrameMode,
    Hash,
    Transaction,
    TransactionTestFiller,
    keccak256,
)

from .spec import Spec, ref_spec_8250

REFERENCE_SPEC_GIT_PATH = ref_spec_8250.git_path
REFERENCE_SPEC_VERSION = ref_spec_8250.version

pytestmark = pytest.mark.valid_from("Bogota")

HASH_VECTORS = {
    vector["name"]: vector
    for vector in json.loads(
        (Path(__file__).parent / "transaction_hash_vectors.json").read_text()
    )
}
"""
The EIP's transaction hash vectors, by name: a copy of its
`assets/eip-8250/transaction-hash-vectors.json`.
"""

VECTOR_VERIFIER = Address(0x2222222222222222222222222222222222222222)
"""Verifier the proof frames of the vectors name."""

VECTOR_BLOB_HASH = Hash(
    0x010657F37554C781402A22917DEE2F75DEF7AB966D7B770905398EBA3C444014
)
"""Blob versioned hash the two-proof vectors carry."""

MAX_KEY = 2**256 - 1
"""Largest 256-bit nonce key used in the multi-key vectors."""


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


@dataclass(frozen=True)
class VectorSpec:
    """Fields that distinguish one EIP-8250 hash vector from another."""

    nonce_keys: List[int]
    nonce: int
    proof_frames: List[Frame]
    verify_state_gas_limit: int
    blob_versioned_hashes: List[Hash]


MIXED_PROOFS = [
    vector_proof(1, 0, b"\x00\x01"),
    vector_proof(2, 3, b"\x00\x02", commit=True),
]

VECTOR_SPECS: Dict[str, VectorSpec] = {
    "legacy-domain-no-proofs": VectorSpec(
        nonce_keys=[],
        nonce=7,
        proof_frames=[],
        verify_state_gas_limit=0,
        blob_versioned_hashes=[],
    ),
    "single-key-empty-proof": VectorSpec(
        nonce_keys=[0],
        nonce=0,
        proof_frames=[vector_proof(1, 0, b"")],
        verify_state_gas_limit=200_000,
        blob_versioned_hashes=[],
    ),
    "mixed": VectorSpec(
        nonce_keys=[128, MAX_KEY],
        nonce=0,
        proof_frames=MIXED_PROOFS,
        verify_state_gas_limit=200_000,
        blob_versioned_hashes=[VECTOR_BLOB_HASH],
    ),
    "different-keys": VectorSpec(
        nonce_keys=[127, MAX_KEY],
        nonce=0,
        proof_frames=MIXED_PROOFS,
        verify_state_gas_limit=200_000,
        blob_versioned_hashes=[VECTOR_BLOB_HASH],
    ),
    "single-use": VectorSpec(
        nonce_keys=[128, MAX_KEY],
        nonce=Spec.MAX_NONCE_SEQ,
        proof_frames=MIXED_PROOFS,
        verify_state_gas_limit=200_000,
        blob_versioned_hashes=[VECTOR_BLOB_HASH],
    ),
    "replace-uncommitted": VectorSpec(
        nonce_keys=[128, MAX_KEY],
        nonce=0,
        proof_frames=[
            vector_proof(1, 0, b"\x00\x02"),
            vector_proof(2, 3, b"\x00\x02", commit=True),
        ],
        verify_state_gas_limit=200_000,
        blob_versioned_hashes=[VECTOR_BLOB_HASH],
    ),
    "replace-committed": VectorSpec(
        nonce_keys=[128, MAX_KEY],
        nonce=0,
        proof_frames=[
            vector_proof(1, 0, b"\x00\x01"),
            vector_proof(2, 3, b"\x00\x01", commit=True),
        ],
        verify_state_gas_limit=200_000,
        blob_versioned_hashes=[VECTOR_BLOB_HASH],
    ),
}
"""Fields of each vector in `transaction_hash_vectors.json`."""


def vector_transaction(name: str) -> Transaction:
    """Return the transaction of the vector `name`, built from its fields."""
    spec = VECTOR_SPECS[name]
    return Transaction(
        chain_id=1,
        nonce_keys=spec.nonce_keys,
        nonce=spec.nonce,
        sender=EOA(Address(0x1111111111111111111111111111111111111111)),
        max_fee=10**18,
        max_priority_fee_per_gas=10**9,
        blob_versioned_hashes=spec.blob_versioned_hashes,
        frames=[
            *spec.proof_frames,
            Frame.verify(
                gas_limit=80_000,
                state_gas_limit=spec.verify_state_gas_limit,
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


@pytest.mark.parametrize("name", VECTOR_SPECS)
def test_transaction_hash_vectors(
    transaction_test: TransactionTestFiller,
    name: str,
) -> None:
    """
    Identify each transaction of the EIP's hash vectors by the encoding,
    canonical signature hash, proof digests, witness hash and tx hash
    the vector gives for it.
    """
    vector = HASH_VECTORS[name]
    tx = vector_transaction(name)
    assert tx.frames is not None

    # The transaction built from the vector's fields is the vector's.
    assert tx.with_signature_and_sender().rlp() == Bytes(
        vector["rawTransaction"]
    )
    signing_bytes = tx.rlp_signing_bytes()
    assert signing_bytes.keccak256() == Hash(vector["sigHash"])
    if "partial" in vector:
        partial = vector["partial"]
        assert signing_bytes == Bytes(partial["signingPreimage"])
        partial_digests = [
            Hash(entry["digest"])
            if "digest" in entry
            else Hash(keccak256(Bytes(entry["proof"])))
            for entry in partial["proofInputs"]
        ]
        assert partial_digests == [
            Hash(digest) for digest in vector["proofDigests"]
        ]
        partial_witness_hash = keccak256(
            b"".join(bytes(digest) for digest in partial_digests)
        )
        assert Hash(partial_witness_hash) == Hash(vector["witnessHash"])
        reconstructed_tx_hash = keccak256(
            b"\x06"
            + rlp.encode(
                [bytes(signing_bytes.keccak256()), bytes(partial_witness_hash)]
            )
        )
        assert Hash(reconstructed_tx_hash) == Hash(vector["txHash"])

    proof_digests = [
        Hash(keccak256(frame.proof_bytes))
        for frame in tx.frames
        if int(frame.mode) == FrameMode.PROOF
    ]
    assert proof_digests == [Hash(digest) for digest in vector["proofDigests"]]
    assert Hash(
        keccak256(b"".join(bytes(digest) for digest in proof_digests))
    ) == Hash(vector["witnessHash"])
    assert tx.hash == Hash(vector["txHash"])

    transaction_test(tx=tx)
