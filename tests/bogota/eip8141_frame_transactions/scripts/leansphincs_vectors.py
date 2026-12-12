"""
Generate `leansphincs_vectors.json`: leanSPHINCS signatures that the
signer of the test framework cannot make, for the proof frame tests.

The framework signs through `py-lean-pq`, which signs correctly and only
as a key of the standard profile. ethereum/lean-sphincs, the repository
the EIP pins, tests its EVM verifier on more than that: signatures the
verifier must accept though no standard signer makes them, and
signatures that one check of the verifier rejects and nothing else does.
Its vectors sign 36-byte messages that end in other bytes than zero,
though, and the protocol verifier only checks `msg` followed by four
zero bytes.

This script makes the same vectors over messages the protocol verifier
can be given. It loads the repository's own recipe, `evm/gen.py`, from a
checkout at the pinned commit, replaces the last four bytes of each
message by zeros and changes nothing else, then keeps some of the
vectors.

Usage, from this directory:

    uv run python leansphincs_vectors.py <checkout of ethereum/lean-sphincs>
"""

import hashlib
import importlib.util
import json
import sys
from pathlib import Path
from typing import Any, Dict, Tuple

import py_lean_pq

REFERENCE_COMMIT = "e03316dff00781c6e11a9ddaba15d3f6b63a87d5"
"""Commit of ethereum/lean-sphincs that the EIP pins."""

REFERENCE_BLOBS = {
    "evm/gen.py": "9a41eb27437167ab917d11c092065f88cc90c879",
    "evm/sphincs.py": "4e2e77201044a7f9855b5dba46e46c14aaf947c4",
    "scripts/scheme.py": "52afe01a26b354f2aa9b7eaa4dcd8f2e19e6f365",
}
"""Git blobs, at `REFERENCE_COMMIT`, of the files the recipe runs."""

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
    "top_leaf_3ffff": (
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
    "root_bit143": (
        "The public key's root differs in its last bit from the root "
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


def load_recipe(checkout: Path) -> Any:
    """
    Return `evm/gen.py` of `checkout` as a module, signing messages that
    end in four zero bytes.
    """
    for name, expected in REFERENCE_BLOBS.items():
        source = (checkout / name).read_bytes()
        blob = hashlib.sha1(
            b"blob %d\x00" % len(source) + source, usedforsecurity=False
        ).hexdigest()
        if blob != expected:
            raise SystemExit(
                f"{checkout / name} is not the file of {REFERENCE_COMMIT}: "
                f"blob {blob}, expected {expected}"
            )
    path = checkout / "evm/gen.py"
    spec = importlib.util.spec_from_file_location("recipe", path)
    assert spec is not None and spec.loader is not None
    recipe: Any = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(recipe)

    message = recipe.message
    recipe.message = lambda tag, j: message(tag, j)[:32] + bytes(4)
    # The recipe ends by writing its vectors into Solidity sources.
    recipe.verifier_source = lambda: None
    recipe.test_source = lambda accepted, rejected: (accepted, rejected)
    return recipe


def named(vectors: Any) -> Dict[str, Vector]:
    """
    Return the recipe's `vectors` by name, the `counter` vector under
    that name alone.
    """
    by_name = {}
    for name, public_key, message, signature in vectors:
        name = name.removeprefix("python_")
        if name.startswith("counter_"):
            name = "counter"
        by_name[name] = (public_key, message, signature)
    return by_name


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
    recipe = load_recipe(Path(sys.argv[1]))
    reference = recipe.sphincs
    _, (accepted, rejected) = recipe.sources()
    valid, invalid = named(accepted), named(rejected)

    for name, vector in (valid | invalid).items():
        assert vector[1][32:] == bytes(4), name
        assert binding_verifies(vector) == (name in valid), name

    control_key, control_message, _ = valid[CONTROL]
    for name in ("second_counter", "counter", "sum_above_layer0"):
        assert (valid | invalid)[name][:2] == (control_key, control_message)

    # Each rejected vector kept passes every check but the one it is for.
    for name in ("sum_above_layer0", "sum_below_layer2"):
        assert verifies_without_sum_check(reference, invalid[name])
    signer_root = control_key[reference.N :]
    assert verifies_under_root(reference, signer_root, invalid["root_bit143"])

    public_key, message, signature = valid["top_leaf_3ffff"]
    index, _ = reference.digest(
        signature[: reference.N],
        public_key[: reference.N],
        public_key[reference.N :],
        message,
    )
    assert reference.position(index, 2) == (0, 0x3FFFF)

    vectors = []
    for name, description in KEPT.items():
        public_key, message, signature = (valid | invalid)[name]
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
