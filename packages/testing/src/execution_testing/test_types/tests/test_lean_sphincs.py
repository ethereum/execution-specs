"""
Test leanSPHINCS keys against the known answer of ethereum/lean-sphincs.

EIP-8141 pins the scheme to `formal/Scheme/Spec.lean` of
ethereum/lean-sphincs at commit
`27c690a43fef4df2077002ab50bbbd0fd5c79f49`. `formal/Tests/Spec.lean` of
that commit runs the scheme on a vector of its Python reference: a key of
the standard profile, a message and the signature. The key and the
signature are rebuilt here from the seed and checked against that vector.
"""

import copy
import hashlib
import pickle
from typing import Any, Callable

import pytest
from ethereum.crypto import lean_sphincs
from ethereum.forks.bogota.vm.protocol_verifiers.leansphincs import (
    leansphincs_verifier,
)

from execution_testing.base_types import (
    LEANSPHINCS_VERIFIER,
    Bytes,
    Hash,
    encode_claim,
)

from ..account_types import LeanSphincsKey
from ..transaction_types import Frame

SEED = bytes(range(0x80, 0xA0))
"""The seed of the vector: the bytes `80 81 … 9f`."""

MESSAGE = bytes(range(0xA0, 0xC8))
"""The message of the vector, of the scheme's length: `a0 a1 … c7`."""

PUBLIC_KEY = bytes.fromhex(
    "4b63438300850703518aa350eae47e8f786ec3f6"
    "759fa3bee2fadfab29a18c6a067d5ec9a48c4e48"
)
"""The public key of the vector."""

SIGNATURE_SHA256 = (
    "ba6a3600fd495fcedbe0bcaeb2a898e100b58449974a0050ad6b8a3a5875ca5d"
)
"""The SHA-256 sum of the signature of the vector."""


def test_known_answer() -> None:
    """
    The key's public key and signature are the vector's, the key is the
    public key, and the signature verifies under the public key, for that
    message only.
    """
    key = LeanSphincsKey(SEED)
    assert key.public_key == PUBLIC_KEY
    assert len(key.public_key) == lean_sphincs.PUBLIC_KEY_LENGTH
    assert bytes(key) == PUBLIC_KEY
    signature = key.sign_message(MESSAGE)
    assert len(signature) == lean_sphincs.SIGNATURE_LENGTH
    assert hashlib.sha256(signature).hexdigest() == SIGNATURE_SHA256
    assert lean_sphincs.verify(PUBLIC_KEY, MESSAGE, signature)
    other_message = bytes([MESSAGE[0] ^ 1]) + MESSAGE[1:]
    assert not lean_sphincs.verify(PUBLIC_KEY, other_message, signature)


def test_sign_message_gives_the_verifier_its_proof() -> None:
    """
    A signed message is the proof the leanSPHINCS verifier accepts for
    the claim of the public key and the 40-byte message, signed as it is.
    No shorter message, padded or not, is a claim the verifier accepts.
    """
    key = LeanSphincsKey(SEED)
    message = Bytes(bytes(Hash(1)) + bytes(range(1, 9)))
    proof = key.sign_message(message)
    assert len(proof) == LeanSphincsKey.signature_length
    assert LeanSphincsKey.signature_length == lean_sphincs.SIGNATURE_LENGTH
    assert LeanSphincsKey.message_length == lean_sphincs.MESSAGE_LENGTH
    assert leansphincs_verifier(encode_claim(key, message) + proof)
    other_message = Bytes(bytes(Hash(2)) + bytes(range(1, 9)))
    assert not leansphincs_verifier(encode_claim(key, other_message) + proof)
    padded = key.sign_message(Bytes(bytes(Hash(1)) + bytes(8)))
    assert not leansphincs_verifier(encode_claim(key, Hash(1)) + padded)
    with pytest.raises(AssertionError):
        key.sign_message(Hash(1))


def test_proof_frame() -> None:
    """
    A leanSPHINCS key's proof frame names its public key as the key of
    a claim over the 40-byte signature hash and leaves room for the
    signature.
    """
    key = LeanSphincsKey(SEED)
    frame = Frame.proof(key)
    assert frame.target == LEANSPHINCS_VERIFIER
    assert frame.proof_claim == encode_claim(key.public_key, bytes(40))
    assert len(frame.proof_bytes) == LeanSphincsKey.signature_length
    assert frame.signed_by is key


@pytest.mark.parametrize(
    "duplicate",
    [
        pytest.param(copy.copy, id="copy"),
        pytest.param(copy.deepcopy, id="deepcopy"),
        pytest.param(lambda key: pickle.loads(pickle.dumps(key)), id="pickle"),
    ],
)
def test_duplicates(duplicate: Callable[[Any], Any]) -> None:
    """
    A copied or unpickled key keeps its bytes, its public key and its
    seed.
    """
    key = LeanSphincsKey(SEED)
    duplicated = duplicate(key)
    assert isinstance(duplicated, LeanSphincsKey)
    assert bytes(duplicated) == bytes(key)
    assert duplicated.public_key == key.public_key
    assert duplicated.seed == key.seed
