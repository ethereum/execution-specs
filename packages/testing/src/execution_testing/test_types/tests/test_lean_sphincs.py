"""
Test leanSPHINCS keys against the known answer of ethereum/lean-sphincs.

EIP-8141 pins the scheme to `formal/Scheme/Spec.lean` of
ethereum/lean-sphincs at commit
`e03316dff00781c6e11a9ddaba15d3f6b63a87d5`. `formal/Tests/Spec.lean` of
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

MESSAGE = bytes(range(0xA0, 0xC4))
"""The message of the vector, of the scheme's length: `a0 a1 … c3`."""

PUBLIC_KEY = bytes.fromhex(
    "44912ee3d24337b15f6a4a72f5a7660a52498f47d487be44cb276ae40de787f98b48a2d3"
)
"""The public key of the vector."""

SIGNATURE_SHA256 = (
    "c4695ca32e892dea01f77d1535bed0482204c3f65590545935a49e7d98fbca85"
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
    signature = key.signature(MESSAGE)
    assert len(signature) == lean_sphincs.SIGNATURE_LENGTH
    assert hashlib.sha256(signature).hexdigest() == SIGNATURE_SHA256
    assert lean_sphincs.verify(PUBLIC_KEY, MESSAGE, signature)
    other_message = bytes([MESSAGE[0] ^ 1]) + MESSAGE[1:]
    assert not lean_sphincs.verify(PUBLIC_KEY, other_message, signature)


def test_sign_message_gives_the_verifier_its_proof() -> None:
    """
    A signed message is the proof the leanSPHINCS verifier accepts for
    the claim of the public key and the message: the signature of the
    message followed by four zero bytes.
    """
    key = LeanSphincsKey(SEED)
    message = Hash(1)
    proof = key.sign_message(message)
    assert len(proof) == LeanSphincsKey.signature_length
    assert LeanSphincsKey.signature_length == lean_sphincs.SIGNATURE_LENGTH
    assert proof == key.signature(message + bytes(4))
    assert leansphincs_verifier(encode_claim(key, message) + proof)
    assert not leansphincs_verifier(encode_claim(key, Hash(2)) + proof)
    assert not leansphincs_verifier(
        encode_claim(key, message) + key.signature(bytes(4) + message)
    )
    wide_message = Bytes(message + bytes(8))
    assert not leansphincs_verifier(encode_claim(key, wide_message) + proof)


def test_proof_frame() -> None:
    """
    A leanSPHINCS key's proof frame names its public key as the key of
    a claim over the 32-byte signature hash and leaves room for the
    signature.
    """
    key = LeanSphincsKey(SEED)
    frame = Frame.proof(key)
    assert frame.target == LEANSPHINCS_VERIFIER
    assert frame.proof_claim == encode_claim(key.public_key, bytes(32))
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
