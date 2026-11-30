"""Proof frame helpers for EIP-8141 frame transaction tests."""

import json
from pathlib import Path
from typing import Any, Optional

from execution_testing import EOA, Bytes, Frame, Hash, P256Signer

from .spec import Spec

DIGEST = Hash(b"\x01" * 32)
"""Explicit `msg` signed by the proofs of explicit-digest claims."""

SECP256K1N = 0xFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFEBAAEDCE6AF48A03BBFD25E8CD0364141
"""Order of the secp256k1 curve."""

SECP256R1N = 0xFFFFFFFF00000000FFFFFFFFFFFFFFFFBCE6FAADA7179E84F3B9CAC2FC632551
"""Order of the NIST P-256 (secp256r1) curve."""

P256_SIGNER = P256Signer(1)
"""The NIST P-256 key `1`, signing the P-256 proofs of the tests."""

P256_SIGNATURE = bytes(P256_SIGNER.sign_message(DIGEST))
"""
A valid P-256 proof over `DIGEST` by `P256_SIGNER`: `r || s || qx || qy`
with low `s`. Malformed proofs tamper with its words.
"""

P256_R, P256_S, P256_QX, P256_QY = (
    int.from_bytes(P256_SIGNATURE[start : start + 32], "big")
    for start in range(0, 128, 32)
)
"""The words of `P256_SIGNATURE`."""

_LEANSPHINCS = json.loads(
    (Path(__file__).parent / "leansphincs_vector.json").read_text()
)
LEANSPHINCS_PUBLIC_KEY = Bytes(_LEANSPHINCS["public_key"])
"""A leanSPHINCS public key, `PK.seed || PK.root`."""

LEANSPHINCS_MSG = Hash(_LEANSPHINCS["msg"])
"""The message `LEANSPHINCS_SIGNATURE` signs: `DIGEST`."""

LEANSPHINCS_SIGNATURE = Bytes(_LEANSPHINCS["signature"])
"""
A valid leanSPHINCS signature of `LEANSPHINCS_MSG` under
`LEANSPHINCS_PUBLIC_KEY`, made with leanVM's reference implementation.
"""

assert LEANSPHINCS_MSG == DIGEST
assert len(LEANSPHINCS_SIGNATURE) == Spec.LEANSPHINCS_SIGNATURE_LENGTH


def secp256k1_digest_proof(signer: EOA, **overrides: Any) -> Frame:
    """
    Return a proof frame proving `signer`'s secp256k1 signature of
    `DIGEST`; keyword arguments override frame fields.
    """
    return Frame.proof(signer, msg=DIGEST, **overrides)


def tampered_secp256k1(
    proof: bytes,
    v: Optional[int] = None,
    r: Optional[int] = None,
    s: Optional[int] = None,
) -> Bytes:
    """Replace components of a `v || r || s` proof."""
    return Bytes(
        (bytes([v]) if v is not None else proof[0:1])
        + (r.to_bytes(32, "big") if r is not None else proof[1:33])
        + (s.to_bytes(32, "big") if s is not None else proof[33:65])
    )


def high_s_complement(proof: bytes) -> Bytes:
    """
    Rewrite a `v || r || s` proof into its high-`s` complement
    `(r, N - s)`, which recovers the same signer but is rejected by the
    canonical-encoding rule.
    """
    s = int.from_bytes(proof[33:65], "big")
    return tampered_secp256k1(proof, v=proof[0] ^ 1, s=SECP256K1N - s)


def p256_proof(r: int, s: int, qx: int, qy: int) -> Bytes:
    """Return the P-256 proof `r || s || qx || qy`."""
    return Bytes(
        b"".join(value.to_bytes(32, "big") for value in (r, s, qx, qy))
    )


def p256_digest_proof(**components: int) -> Bytes:
    """
    Return `P256_SIGNATURE` with the given words replaced, for variants
    that break the rule on one component and nothing else.
    """
    words = dict(r=P256_R, s=P256_S, qx=P256_QX, qy=P256_QY)
    words.update(components)
    return p256_proof(**words)
