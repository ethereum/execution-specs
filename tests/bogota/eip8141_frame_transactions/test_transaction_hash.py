"""
Transaction hash tests for
[EIP-8141: Frame Transaction](https://eips.ethereum.org/EIPS/eip-8141).

A frame transaction is identified by
`keccak256(0x06 || rlp([sig_hash, witness_hash]))`, where `witness_hash`
is the keccak256 digest of the concatenated keccak256 digests of its
proofs, in frame order. The canonical signature hash elides every
proof to its length, so the identifying hash alone tells apart two
transactions that differ only in a proof.
"""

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
"""The EIP's transaction hash vectors, by name."""

VECTOR_VERIFIER = Address(0x2222222222222222222222222222222222222222)
"""Verifier the proof frames of the vectors name."""

VECTOR_BLOB_HASH = Hash(
    0x010657F37554C781402A22917DEE2F75DEF7AB966D7B770905398EBA3C444014
)
"""Blob versioned hash the vectors with two proof frames carry."""


def vector_proof(*, key: bytes | int, msg: bytes | int, proof: bytes) -> Frame:
    """
    Return a proof frame as the vectors budget it, an integer `key` or
    `msg` standing for its 32-byte word.
    """
    return Frame.proof(
        key=Hash(key) if isinstance(key, int) else Bytes(key),
        msg=Hash(msg) if isinstance(msg, int) else Bytes(msg),
        proof=proof,
        target=VECTOR_VERIFIER,
        gas_limit=8_000,
    )


COUNTING_KEY = bytes(range(0x01, 0x21))
"""The 32-byte key of the vectors with a counting key."""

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
    "variable-sighash": [
        vector_proof(key=bytes(32) + b"\x01" * 8, msg=0, proof=b""),
    ],
    "variable-32-40": [
        vector_proof(
            key=COUNTING_KEY, msg=bytes(range(0x21, 0x49)), proof=b"\x00\xfe"
        ),
    ],
    "variable-40-32": [
        vector_proof(
            key=bytes(range(0x01, 0x29)),
            msg=bytes(range(0x29, 0x49)),
            proof=b"\x00\xfe",
        ),
    ],
    "wide-40": [vector_proof(key=COUNTING_KEY, msg=bytes(40), proof=b"")],
    "literal-40": [
        vector_proof(key=COUNTING_KEY, msg=bytes(39) + b"\x01", proof=b"")
    ],
    "literal-41": [vector_proof(key=COUNTING_KEY, msg=bytes(41), proof=b"")],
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
    vector gives for it, with both signature hashes the vector gives.
    """
    vector = HASH_VECTORS[name]
    tx = vector_transaction(name)

    # The transaction built from the vector's fields is the vector's.
    assert tx.with_signature_and_sender().rlp() == vector.raw_transaction
    assert tx.rlp_signing_bytes().keccak256() == vector.sig_hash
    assert tx.signature_hash_40 == vector.wide_sig_hash
    assert tx.hash == vector.tx_hash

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

    The canonical signature hash elides every proof to its length, so
    replacing a proof, or swapping two of them under one claim, leaves
    that hash as it was: there only the witness tells the two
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
    signature_hash = tx.rlp_signing_bytes().keccak256()
    original_signature_hash = original.rlp_signing_bytes().keccak256()
    assert (signature_hash == original_signature_hash) is same_signature_hash
    assert tx.hash != original.hash
    # The hash is not that of the transaction's encoding.
    assert tx.hash != tx.with_signature_and_sender().rlp().keccak256()

    transaction_test(pre=pre, tx=tx)
