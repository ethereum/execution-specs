"""
Test leanSPHINCS keys against EthLib's known answer.

EIP-8141 pins the scheme to the `lean_sphincs` crate of leanEthereum/leanVM
at commit `f26be5b12a353776deca4bd44c5834c9bc773691`. The crate keeps the
test cases of ethereum/EthLib's former `Cryptography/Sphincs` module under
`crates/lean_sphincs/tests/lean_sphincs/ethlib`. The `key_gen` and `sign`
known-answer cases are rebuilt from the key's output and checked against
the `SHA256SUMS` of that directory.
"""

import copy
import hashlib
import pickle
from typing import Any, Callable

import pytest
from ethereum.crypto import lean_sphincs

from execution_testing.base_types import LEANSPHINCS_VERIFIER, Hash

from ..account_types import LeanSphincsKey
from ..transaction_types import Frame

SEED = bytes((37 * i + 11) % 256 for i in range(32))
"""The seed of EthLib's known answer: byte `i` is `37 i + 11`."""

MESSAGE = Hash(bytes(7 * i + 3 for i in range(32)))
"""The message of EthLib's known answer: byte `i` is `7 i + 3`."""

KEY_GEN_SHA256 = (
    "92ef6600e2ef7ea31662e030843c09c2fd595beede003ed831dee5e2b899e43b"
)
"""EthLib's sum of `key_gen/key_gen_known_answer/data.yaml`."""

SIGN_SHA256 = (
    "7998aa54e0e40298fb908c6d03060bd10cb343d394b51eafc88b384b7bd0b3a7"
)
"""EthLib's sum of `sign/sign_known_answer/data.yaml`."""


def data_yaml_sha256(inputs: dict[str, bytes], output: bytes) -> str:
    """Return the sum of a case's `data.yaml`, as EthLib writes it."""
    lines = ["input:"]
    lines += [
        f"  {name}: '0x{bytes(value).hex()}'" for name, value in inputs.items()
    ]
    lines.append(f"output: '0x{bytes(output).hex()}'")
    return hashlib.sha256(("\n".join(lines) + "\n").encode()).hexdigest()


def test_ethlib_known_answer() -> None:
    """
    The key's public key and signature are EthLib's known answer, and the
    signature verifies under the public key, for that message only.
    """
    key = LeanSphincsKey(SEED)
    assert data_yaml_sha256({"seed": SEED}, bytes(key)) == KEY_GEN_SHA256
    signature = key.sign_message(MESSAGE)
    assert len(signature) == LeanSphincsKey.signature_length
    assert (
        data_yaml_sha256({"seed": SEED, "message": MESSAGE}, signature)
        == SIGN_SHA256
    )
    assert lean_sphincs.verify(bytes(key), MESSAGE, signature)
    other_message = bytes([MESSAGE[0] ^ 1]) + MESSAGE[1:]
    assert not lean_sphincs.verify(bytes(key), other_message, signature)


def test_proof_frame() -> None:
    """A leanSPHINCS key's proof frame names its public key."""
    key = LeanSphincsKey(SEED)
    frame = Frame.proof(key)
    assert frame.target == LEANSPHINCS_VERIFIER
    assert frame.claim is not None and frame.claim.key == bytes(key)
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
    """A copied or unpickled key keeps its public key and its seed."""
    key = LeanSphincsKey(SEED)
    duplicated = duplicate(key)
    assert isinstance(duplicated, LeanSphincsKey)
    assert bytes(duplicated) == bytes(key)
    assert duplicated.seed == key.seed
