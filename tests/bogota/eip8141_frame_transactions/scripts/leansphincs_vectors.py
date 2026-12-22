"""
Extract `leansphincs_vectors.json`: leanSPHINCS signatures that the
signer of the test framework cannot make, for the proof frame tests.

The framework signs through `py-lean-pq`, which signs correctly and only
as a key of the standard profile. ethereum/lean-sphincs, the repository
the EIP pins, tests its EVM verifier on more than that: signatures the
verifier must accept though no standard signer makes them, and
signatures that one check of the verifier rejects and nothing else does.
Its vectors sign 40-byte messages as they are, as the protocol verifier
does.

This script reads those vectors from `evm/test/LeanSphincs.t.sol`, which
the repository's `evm/gen.py` writes, in a checkout at the pinned
commit, keeps some of them, and checks each against `py-lean-pq` and the
repository's reference verifier, `evm/sphincs.py`.

Usage, from this directory:

    uv run python leansphincs_vectors.py <checkout of ethereum/lean-sphincs>
"""

import hashlib
import importlib.util
import json
import re
import sys
from pathlib import Path
from typing import Any, Dict, Tuple

import py_lean_pq

REFERENCE_COMMIT = "27c690a43fef4df2077002ab50bbbd0fd5c79f49"
"""Commit of ethereum/lean-sphincs that the EIP pins."""

REFERENCE_BLOBS = {
    "evm/test/LeanSphincs.t.sol": "a017bcc134e6d1da5abb4917f2d6920d50a56b6c",
    "evm/sphincs.py": "7c8a3ad1c916365a0f3546648fe0072fc7bb1749",
}
"""Git blobs, at `REFERENCE_COMMIT`, of the files this script reads."""

KEPT = {
    "second_counter": (
        "The bottom one-time signature uses the second counter whose "
        "digits reach the sum, not the first as a signer does: the "
        "verifier checks the sum alone."
    ),
    "counter": (
        "The bottom one-time signature uses a counter whose four bytes "
        "are distinct and not zero."
    ),
    "top_leaf_fffff": (
        "A signature at the last leaf of the top tree, which a key of "
        "the standard profile does not keep."
    ),
    "sum_above_layer0": (
        "The bottom one-time signature is made at a digit sum one above "
        "the scheme's: only the sum check rejects it."
    ),
    "sum_below_layer2": (
        "The top one-time signature is made at a digit sum one below "
        "the scheme's: only the sum check rejects it."
    ),
    "root_bit159": (
        "The public key's root differs in its first bit from the root "
        "the signature opens: only the comparison of the roots rejects "
        "it."
    ),
}
"""
The vectors kept, by the repository's name for them, with what each is.
The repository names the vector `counter` after the counter it finds.
"""

CONTROL = "key1_3"
"""
The valid signature that the kept vectors of the standard profile are
made from: they have its key and its message.
"""

OUTPUT = Path(__file__).parent.parent / "leansphincs_vectors.json"

Vector = Tuple[bytes, bytes, bytes]
"""A public key, a message and a signature."""

TEST = re.compile(
    r"function test_python_(\w+)\(\)[^{]*\{\s*(check|refused)\("
    r"[^;]*?(0x[0-9a-f]{64}),\s*(0x[0-9a-f]{64}),\s*"
    r"(0x[0-9a-f]{64}),\s*(0x[0-9a-f]{64}),\s*hex\"([0-9a-f]+)\"",
    re.S,
)
"""
A test of `LeanSphincs.t.sol`: its name, whether it checks a valid
signature or one the verifier refuses, the words `P`, `root`, `m0` and
`m1` it calls the verifier with, and the signature.
"""


def read_checked(checkout: Path, name: str) -> bytes:
    """Return the file `name` of `checkout`, if it is the pinned one."""
    source = (checkout / name).read_bytes()
    blob = hashlib.sha1(
        b"blob %d\x00" % len(source) + source, usedforsecurity=False
    ).hexdigest()
    if blob != REFERENCE_BLOBS[name]:
        raise SystemExit(
            f"{checkout / name} is not the file of {REFERENCE_COMMIT}: "
            f"blob {blob}, expected {REFERENCE_BLOBS[name]}"
        )
    return source


def load_reference(checkout: Path) -> Any:
    """Return `evm/sphincs.py` of `checkout` as a module."""
    read_checked(checkout, "evm/sphincs.py")
    path = checkout / "evm/sphincs.py"
    spec = importlib.util.spec_from_file_location("reference", path)
    assert spec is not None and spec.loader is not None
    reference: Any = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(reference)
    return reference


def read_vectors(
    checkout: Path, hash_length: int
) -> Tuple[Dict[str, Vector], Dict[str, Vector]]:
    """
    Return the valid and the refused vectors of `LeanSphincs.t.sol`, by
    name, the `counter` vector under that name alone.

    The test splits the public key `P || root` and the 40-byte message
    into words: `P` and `root` fill the top of a word each, `m0` is the
    message's first 32 bytes and `m1` the top of the word after it.
    """
    source = read_checked(checkout, "evm/test/LeanSphincs.t.sol").decode()
    valid: Dict[str, Vector] = {}
    refused: Dict[str, Vector] = {}
    for name, kind, p, root, m0, m1, signature in TEST.findall(source):
        if name.startswith("counter_"):
            name = "counter"
        words = [bytes.fromhex(word[2:]) for word in (p, root, m0, m1)]
        public_key = words[0][:hash_length] + words[1][:hash_length]
        message = words[2] + words[3][: 2 * hash_length - 32]
        vector = (public_key, message, bytes.fromhex(signature))
        (valid if kind == "check" else refused)[name] = vector
    return valid, refused


def binding_verifies(vector: Vector) -> bool:
    """Return whether `py-lean-pq`, which the spec verifies by, accepts."""
    try:
        py_lean_pq.sphincs_verify(*vector)
    except py_lean_pq.LeanPqError:
        return False
    return True


class AnyDigitSum:
    """A digit sum that every sum of digits equals."""

    def __eq__(self, other: object) -> bool:
        """Return that `other` is this sum."""
        return True

    def __ne__(self, other: object) -> bool:
        """Return that `other` is not another sum."""
        return False


def verifies_without_sum_check(reference: Any, vector: Vector) -> bool:
    """
    Return whether the reference verifier accepts `vector` once its
    digit sum check passes for every sum.
    """
    scheme_total = reference.T
    reference.T = AnyDigitSum()
    try:
        return reference.verify(*vector)
    finally:
        reference.T = scheme_total


def verifies_under_root(reference: Any, root: bytes, vector: Vector) -> bool:
    """
    Return whether the reference verifier accepts `vector` once the
    signature has only to open `root`, the message digest still taken
    with the root of the vector's key.
    """
    public_key, message, signature = vector
    key_root = public_key[reference.N :]
    digest = reference.digest
    reference.digest = lambda r, p, _, m: digest(r, p, key_root, m)
    try:
        return reference.verify(
            public_key[: reference.N] + root, message, signature
        )
    finally:
        reference.digest = digest


def main() -> None:
    """Write the vectors."""
    if len(sys.argv) != 2:
        raise SystemExit(__doc__)
    checkout = Path(sys.argv[1])
    reference = load_reference(checkout)
    valid, refused = read_vectors(checkout, reference.N)
    assert set(KEPT) <= set(valid) | set(refused)

    for name in KEPT:
        vector = (valid | refused)[name]
        assert len(vector[1]) == reference.MSG_LEN, name
        assert binding_verifies(vector) == (name in valid), name
        assert reference.verify(*vector) == (name in valid), name

    control_key, control_message, _ = valid[CONTROL]
    for name in ("second_counter", "counter", "sum_above_layer0"):
        assert (valid | refused)[name][:2] == (control_key, control_message)

    # Each refused vector kept passes every check but the one it is for.
    for name in ("sum_above_layer0", "sum_below_layer2"):
        assert verifies_without_sum_check(reference, refused[name])
    signer_root = control_key[reference.N :]
    assert verifies_under_root(reference, signer_root, refused["root_bit159"])

    public_key, message, signature = valid["top_leaf_fffff"]
    index, _ = reference.digest(
        signature[: reference.N],
        public_key[: reference.N],
        public_key[reference.N :],
        message,
    )
    assert reference.position(index, 2) == (0, 0xFFFFF)

    vectors = []
    for name, description in KEPT.items():
        public_key, message, signature = (valid | refused)[name]
        vectors.append(
            {
                "name": name,
                "description": description,
                "publicKey": "0x" + public_key.hex(),
                "message": "0x" + message.hex(),
                "signature": "0x" + signature.hex(),
                "valid": name in valid,
            }
        )
    OUTPUT.write_text(json.dumps(vectors, indent=2) + "\n")


if __name__ == "__main__":
    main()
