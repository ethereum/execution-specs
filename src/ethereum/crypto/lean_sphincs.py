"""
leanSPHINCS signature verification.

leanSPHINCS is a stateless hash-based signature scheme: SLH-DSA (FIPS 205)
with WOTS+C as its one-time signature, under a hypertree of three layers.
Its verification hashes only with Keccak-256. A public key is
`PK.seed || PK.root`, two hash values of the scheme, and a message is as
long as a public key.

The scheme and both encodings are those of `formal/Scheme/Spec.lean` of
[lean-sphincs] at commit `27c690a43fef4df2077002ab50bbbd0fd5c79f49`.
Verification calls [py-lean-pq], the Python bindings of [leanVM], which
implements that scheme.

[lean-sphincs]: https://github.com/ethereum/lean-sphincs
[leanVM]: https://github.com/leanEthereum/leanVM
[py-lean-pq]: https://github.com/leanEthereum/leanVM/tree/main/bindings
"""

from typing import Final

import py_lean_pq

PUBLIC_KEY_LENGTH: Final[int] = 40
"""Length of a public key: `PK.seed || PK.root`."""

MESSAGE_LENGTH: Final[int] = 40
"""Length of a signed message."""

SIGNATURE_LENGTH: Final[int] = 6772
"""Length of a signature."""


def verify(public_key: bytes, message: bytes, signature: bytes) -> bool:
    """
    Check whether `signature` is a valid leanSPHINCS signature of
    `message` under `public_key`.

    Every input of the right lengths is decoded: there is no encoding a
    verifier could reject before hashing.
    """
    if (
        len(public_key) != PUBLIC_KEY_LENGTH
        or len(message) != MESSAGE_LENGTH
        or len(signature) != SIGNATURE_LENGTH
    ):
        return False
    try:
        py_lean_pq.sphincs_verify(
            bytes(public_key), bytes(message), bytes(signature)
        )
    except py_lean_pq.LeanPqError:
        return False
    return True
