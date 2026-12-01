"""
leanSPHINCS signature verification.

.. contents:: Table of Contents
    :backlinks: none
    :local:

Introduction
------------

leanSPHINCS is a stateless hash-based signature scheme over Keccak-256:
SLH-DSA (FIPS 205) with WOTS+C as its one-time signature, under a
hypertree of three layers of heights 8, 8 and 10. A public key is
`PK.seed || PK.root`, 32 bytes, and a signature is 7740 bytes.

The scheme and both encodings are those of the `Cryptography/Sphincs`
module of [EthLib] at commit `f0e41b61ed6349f7ae35e8a4528c7da847bf27a8`.
Verification calls [py-lean-pq], the Python bindings of leanVM's
implementation of that module.

[EthLib]: https://github.com/ethereum/EthLib
[py-lean-pq]: https://github.com/leanEthereum/leanVM/tree/main/bindings
"""

from typing import Final

import py_lean_pq

PUBLIC_KEY_LENGTH: Final[int] = 32
"""Length of a public key: `PK.seed || PK.root`."""

MESSAGE_LENGTH: Final[int] = 32
"""Length of a signed message."""

SIGNATURE_LENGTH: Final[int] = 7740
"""Length of a signature."""


def verify(public_key: bytes, message: bytes, signature: bytes) -> bool:
    """
    Check whether `signature` is a valid leanSPHINCS signature of the
    32-byte `message` under `public_key`.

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
