"""
Transaction hash tests for
[EIP-8141: Frame Transaction](https://eips.ethereum.org/EIPS/eip-8141).

A frame transaction is identified by its canonical signature hash, which
commits to every claim and to the length of its proof. Transactions that
differ only in proofs of the same length share it. Only the tree hash of
the whole transaction, which the transactions trie holds and the payload
hash is taken from, tells them apart.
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
                value=100 * 10**18,
                data=Bytes("0x0080ff"),
            ),
        ],
    )


@pytest.mark.parametrize(
    "name",
    [pytest.param(name, id=name) for name in VECTOR_PROOF_FRAMES],
)
def test_transaction_hash_vectors(
    transaction_test: TransactionTestFiller,
    name: str,
) -> None:
    """
    Hash each transaction of the EIP's hash vectors as the vector does.
    """
    vector = HASH_VECTORS[name]
    tx = vector_transaction(name)

    # The transaction built from the vector's fields is the vector's.
    assert tx.with_signature_and_sender().rlp() == vector.raw_transaction
    assert tx.signature_hash == vector.sig_hash
    assert tx.signature_hash_40 == vector.wide_sig_hash
    assert tx.hash == vector.tx_hash == tx.signature_hash
    trie_value = tx.trie_value()
    assert trie_value == bytes([Spec.FRAME_TX_TYPE]) + vector.tx_root
    assert trie_value[1:33] == vector.payload_hash

    transaction_test(tx=tx)


PROOFS = [bytes([byte]) * 4 for byte in (1, 2, 3)]
"""Three proofs of one length."""


@pytest.mark.parametrize(
    "variant,same_hash",
    [
        pytest.param("proof_replaced", True, id="proof_replaced"),
        pytest.param("proofs_swapped", True, id="proofs_swapped"),
        pytest.param("proof_lengthened", False, id="proof_lengthened"),
        pytest.param("proof_frame_repeated", False, id="proof_frame_repeated"),
    ],
)
def test_transaction_hash_elides_proofs(
    transaction_test: TransactionTestFiller,
    pre: Alloc,
    variant: str,
    same_hash: bool,
) -> None:
    """
    Identify a transaction by its canonical signature hash, which commits
    to the length of each proof but not to its bytes, so only the value in
    the transactions trie tells apart transactions that differ in a proof
    of one length.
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
    elif variant == "proof_lengthened":
        proof_frames = [original_frames[0], proof_frame(PROOFS[1] + b"\x00")]
    elif variant == "proof_frame_repeated":
        proof_frames = [*original_frames, original_frames[1]]
    else:
        raise ValueError(f"unknown variant: {variant}")

    original = build(original_frames)
    tx = build(proof_frames)
    assert tx.hash == tx.signature_hash
    assert (tx.hash == original.hash) is same_hash
    assert (
        tx.with_signature_and_sender().trie_value()
        != original.with_signature_and_sender().trie_value()
    )

    transaction_test(pre=pre, tx=tx)
