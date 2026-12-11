"""Proof frame helpers for EIP-8141 frame transaction tests."""

from itertools import count
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from cryptography.hazmat.primitives.asymmetric import ec
from execution_testing import (
    EOA,
    Address,
    Bytes,
    Conditional,
    Frame,
    Hash,
    LeanSphincsKey,
    Op,
    P256Signer,
    keccak256,
)
from execution_testing.base_types import CamelModel
from pydantic import TypeAdapter
from spec256k1 import PrivateKey

from tests.osaka.eip7951_p256verify_precompiles.spec import Spec as Spec7951

from .spec import Spec

DIGEST = Hash(b"\x01" * 32)
"""Explicit `msg` signed by the proofs of explicit-digest claims."""

SECP256K1N = 0xFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFEBAAEDCE6AF48A03BBFD25E8CD0364141
"""Order of the secp256k1 curve."""

SECP256K1P = 0xFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFEFFFFFC2F
"""Field prime of the secp256k1 curve."""

SECP256R1N = 0xFFFFFFFF00000000FFFFFFFFFFFFFFFFBCE6FAADA7179E84F3B9CAC2FC632551
"""Order of the NIST P-256 (secp256r1) curve."""

SECP256R1P = 0xFFFFFFFF00000001000000000000000000000000FFFFFFFFFFFFFFFFFFFFFFFF
"""Field prime of the NIST P-256 (secp256r1) curve."""

SECP256K1_NON_RESIDUE_R = next(
    x
    for x in count(1)
    if pow(x**3 + 7, (SECP256K1P - 1) // 2, SECP256K1P) == SECP256K1P - 1
)
"""
The least `r` that is no point's x-coordinate on secp256k1, since
`r^3 + 7` is not a square: no public key recovers from it.
"""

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

P256_CONTRACT_VERIFIER_CODE = (
    Op.CALLDATACOPY(0, 32, 160)
    + Op.POP(Op.STATICCALL(Op.GAS, Spec7951.P256VERIFY, 0, 160, 160, 32))
    + Conditional(
        condition=Op.AND(
            Op.AND(Op.EQ(Op.CALLDATASIZE, 192), Op.EQ(Op.MLOAD(160), 1)),
            Op.EQ(Op.AND(Op.SHA3(96, 64), 2**160 - 1), Op.CALLDATALOAD(0)),
        ),
        if_true=Op.STOP,
        if_false=Op.REVERT(0, 0),
    )
)
"""
A contract verifier of P-256 signatures: it accepts the proof
`r || s || qx || qy` when the `P256VERIFY` precompile confirms it over
`msg` and the public key hashes to `key`, within the pure context. It
cannot check a secp256k1 signature the same way: `ecrecover` reads the
recovered account's code under EIP-8151, so the pure context halts a
call to it.
"""

LEANSPHINCS_KEY = LeanSphincsKey(b"\x11" * 32)
"""The leanSPHINCS key grown from the seed `0x11` repeated 32 times."""

LEANSPHINCS_PUBLIC_KEY = LEANSPHINCS_KEY.public_key
"""
`LEANSPHINCS_KEY`'s public key, `PK.seed || PK.root`. The key of its
claims is its hash, the bytes of `LEANSPHINCS_KEY`.
"""

LEANSPHINCS_SIGNATURE = Bytes(
    LEANSPHINCS_KEY.sign_message(DIGEST)[Spec.LEANSPHINCS_PUBLIC_KEY_LENGTH :]
)
"""
The signature in `LEANSPHINCS_KEY`'s valid proof of `DIGEST`, which is
`LEANSPHINCS_PUBLIC_KEY` followed by it.
"""

assert len(LEANSPHINCS_PUBLIC_KEY) == Spec.LEANSPHINCS_PUBLIC_KEY_LENGTH
assert len(LEANSPHINCS_SIGNATURE) == Spec.LEANSPHINCS_SIGNATURE_LENGTH


def _leansphincs_signature_parts() -> Dict[str, int]:
    hash_length = 18
    fors_trees, fors_height = 16, 10
    chains = 36
    parts = {
        "randomizer": 0,
        "fors_secret": hash_length,
        "fors_path": 2 * hash_length,
    }
    at = hash_length + fors_trees * (1 + fors_height) * hash_length
    for layer, height in enumerate((5, 5, 18)):
        parts[f"counter_{layer}"] = at
        parts[f"chain_{layer}"] = at + 4
        parts[f"path_{layer}"] = at + 4 + chains * hash_length
        at += 4 + (chains + height) * hash_length
    assert at == Spec.LEANSPHINCS_SIGNATURE_LENGTH
    return parts


LEANSPHINCS_SIGNATURE_PARTS = _leansphincs_signature_parts()
"""
Where the parts of a leanSPHINCS signature start: its randomizer, the
secret and the path of its first FORS opening, and the counter, the
chain values and the path of each layer's one-time signature, with
layer 0 the bottom one.
"""


class LeanSphincsVector(CamelModel):
    """
    A leanSPHINCS signature that `LeanSphincsKey` cannot make, of a
    36-byte message under a public key, and whether it is valid.
    """

    name: str
    description: str
    public_key: Bytes
    message: Bytes
    signature: Bytes
    valid: bool


LEANSPHINCS_VECTORS: Dict[str, LeanSphincsVector] = {
    vector.name: vector
    for vector in TypeAdapter(List[LeanSphincsVector]).validate_json(
        (Path(__file__).parent / "leansphincs_vectors.json").read_text()
    )
}
"""
Vectors of ethereum/lean-sphincs, by name, made again over messages
that end in four zero bytes: valid signatures no standard signer makes,
and ones that a single check of the verifier rejects.
`scripts/leansphincs_vectors.py` generates them.
"""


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


def p256_key(proof: bytes) -> Bytes:
    """
    Return the claim `key` of the P-256 proof `r || s || qx || qy`: the
    address `keccak256(qx || qy)[12:]`, left-padded.
    """
    return Bytes(bytes(keccak256(proof[64:128])[12:]).rjust(32, b"\x00"))


def _half_order_private_key(r: int, k: int, order: int) -> int:
    """
    Return the private key whose ECDSA signature of `DIGEST` with nonce
    `k` and nonce point x-coordinate `r` has `s = order // 2`, the
    highest `s` the low-`s` rule admits.
    """
    z = int.from_bytes(DIGEST, "big")
    return ((order // 2) * k - z) * pow(r, -1, order) % order


def secp256k1_half_order_proof() -> Tuple[Bytes, Bytes]:
    """
    Return a claim `key` and a valid secp256k1 proof of `DIGEST` under it
    whose `s` is `N // 2`.
    """
    k = 2
    nonce_point = PrivateKey(k.to_bytes(32, "big")).public_key
    compressed = nonce_point.format(compressed=True)
    r = int.from_bytes(compressed[1:], "big")
    v = compressed[0] - 2
    d = _half_order_private_key(r, k, SECP256K1N)
    public_key = PrivateKey(d.to_bytes(32, "big")).public_key
    address = keccak256(public_key.format(compressed=False)[1:])[12:]
    proof = (
        bytes([v])
        + r.to_bytes(32, "big")
        + (SECP256K1N // 2).to_bytes(32, "big")
    )
    return Bytes(bytes(address).rjust(32, b"\x00")), Bytes(proof)


def _p256_public_point(private_key: int) -> Tuple[int, int]:
    numbers = (
        ec.derive_private_key(private_key, ec.SECP256R1())
        .public_key()
        .public_numbers()
    )
    return numbers.x, numbers.y


def p256_half_order_proof() -> Bytes:
    """
    Return a valid P-256 proof of `DIGEST` whose `s` is `N // 2`, under
    the key it names.
    """
    k = 2
    r = _p256_public_point(k)[0] % SECP256R1N
    d = _half_order_private_key(r, k, SECP256R1N)
    return p256_proof(r, SECP256R1N // 2, *_p256_public_point(d))


def protocol_verifier_proof(
    verifier: Address, secp256k1_signer: EOA, **overrides: Any
) -> Frame:
    """
    Return a proof frame with a proof the protocol verifier `verifier`
    accepts: by `secp256k1_signer` for the secp256k1 verifier, and by the
    fixed key of these helpers for each other scheme. Keyword arguments
    are those of `Frame.proof`.
    """
    for signer in (secp256k1_signer, P256_SIGNER, LEANSPHINCS_KEY):
        if signer.proof_verifier == verifier:
            return Frame.proof(signer, **overrides)
    raise ValueError(f"no signer for the protocol verifier {verifier}")


def secp256k1_proof_with_nonce(signer: EOA, nonce: int) -> Bytes:
    """
    Return `signer`'s valid secp256k1 proof `v || r || s` of `DIGEST`
    made with the ECDSA nonce `nonce`, so not the proof its
    deterministic signing gives.
    """
    assert signer.key is not None
    nonce_point = PrivateKey(nonce.to_bytes(32, "big")).public_key
    compressed = nonce_point.format(compressed=True)
    r = int.from_bytes(compressed[1:], "big")
    v = compressed[0] - 2
    z = int.from_bytes(DIGEST, "big")
    d = int.from_bytes(signer.key, "big")
    s = pow(nonce, -1, SECP256K1N) * (z + r * d) % SECP256K1N
    if s > SECP256K1N // 2:
        # The low-`s` form of the same signature.
        s, v = SECP256K1N - s, v ^ 1
    return Bytes(bytes([v]) + r.to_bytes(32, "big") + s.to_bytes(32, "big"))
