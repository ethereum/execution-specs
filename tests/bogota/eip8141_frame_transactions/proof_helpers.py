"""Proof frame helpers for EIP-8141 frame transaction tests."""

from itertools import count
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from execution_testing import (
    EOA,
    Address,
    Bytecode,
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
from spec256k1 import PrivateKey, PublicKey

from tests.osaka.eip7951_p256verify_precompiles.spec import Spec as Spec7951

from .spec import Spec

DIGEST = Hash(b"\x01" * 32)
"""Explicit `msg` signed by the proofs of explicit-digest claims."""

WIDE_DIGEST = Bytes(bytes(DIGEST) + bytes(range(1, 9)))
"""
Explicit 40-byte `msg` signed by the proofs of explicit-digest claims of
a signer of 40-byte messages, such as a leanSPHINCS key.
"""

ClaimField = int | Bytecode | bytes
"""
A claim's `key` or `msg`: an integer or code is one 32-byte word, and
bytes are the field itself, a key shorter than a word left-padded.
"""


def _claim_field_bytes(field: ClaimField, *, is_key: bool) -> bytes | None:
    """Return a field given as bytes, or `None` for a 32-byte word."""
    if not isinstance(field, bytes):
        return None
    if is_key and len(field) < 32:
        return bytes(field).rjust(32, b"\x00")
    return bytes(field)


def write_claim(
    key: ClaimField,
    msg: ClaimField | None = None,
    *,
    msg_length: int = 32,
) -> Tuple[Bytecode, int, int]:
    """
    Return code writing the claim `k || m || key || msg` to memory from
    offset zero, the claim's length, and the memory size the code leaves.

    A `msg` left unset is `msg_length` zero bytes, which stand for the
    signature hash of that length when it is 32 or 40, and a `msg` given
    as a word is followed by zero bytes up to `msg_length`. The code writes
    each field after the one before, in whole words, so the claim is
    exact however memory was used before. The memory sizes it declares,
    for the gas a test budgets, assume that memory starts empty.
    """
    if msg is None:
        msg = bytes(msg_length)
    key_bytes = _claim_field_bytes(key, is_key=True)
    key_length = 32 if key_bytes is None else len(key_bytes)
    msg_bytes = _claim_field_bytes(msg, is_key=False)
    if msg_bytes is not None:
        msg_length = len(msg_bytes)
    key_start = Spec.CLAIM_LENGTHS_SIZE
    msg_start = key_start + key_length
    length = msg_start + msg_length

    memory_size = 0
    code = Bytecode()

    def store(offset: int, value: int | Bytecode | bytes) -> None:
        nonlocal code, memory_size
        new_memory_size = max(memory_size, (offset + 32 + 31) // 32 * 32)
        code += Op.MSTORE(
            offset,
            value,
            old_memory_size=memory_size,
            new_memory_size=new_memory_size,
        )
        memory_size = new_memory_size

    def store_field(
        start: int,
        field: ClaimField,
        field_bytes: bytes | None,
        field_length: int,
    ) -> None:
        if field_bytes is None:
            assert isinstance(field, (int, Bytecode))
            store(start, field)
            for at in range(32, field_length, 32):
                store(start + at, 0)
            return
        for at in range(0, len(field_bytes), 32):
            store(start + at, field_bytes[at : at + 32].ljust(32, b"\x00"))

    store(0, (key_length << 248) | (msg_length << 240))
    store_field(key_start, key, key_bytes, key_length)
    store_field(msg_start, msg, msg_bytes, msg_length)
    return code, length, memory_size


def has_claim(
    verifier: int | Bytecode | Address,
    key: ClaimField,
    msg: ClaimField | None = None,
    *,
    msg_length: int = 32,
) -> Bytecode:
    """
    Return code testing for the claim of `key` and `msg` under `verifier`
    with `HASCLAIM`, after writing it to memory with `write_claim`, which
    gives the meaning of each operand.
    """
    code, length, memory_size = write_claim(key, msg, msg_length=msg_length)
    return code + Op.HASCLAIM(
        verifier,
        0,
        length,
        data_size=length,
        old_memory_size=memory_size,
        new_memory_size=memory_size,
    )


SECP256K1N = 0xFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFEBAAEDCE6AF48A03BBFD25E8CD0364141
"""Order of the secp256k1 curve."""

SECP256K1P = 0xFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFEFFFFFC2F
"""Field prime of the secp256k1 curve."""

SECP256K1_NON_RESIDUE_R = next(
    x
    for x in count(1)
    if pow(x**3 + 7, (SECP256K1P - 1) // 2, SECP256K1P) == SECP256K1P - 1
)
"""
The least `r` that is no point's x-coordinate on secp256k1, since
`r^3 + 7` is not a square: no public key recovers from it.
"""

SECP256K1_OVERFLOW_R = next(
    x
    for x in count(1)
    if x + SECP256K1N < SECP256K1P
    and pow((x + SECP256K1N) ** 3 + 7, (SECP256K1P - 1) // 2, SECP256K1P) == 1
)
"""
The least `r` for which `r + N` is a point's x-coordinate on secp256k1:
a signature with it recovers through that point, with recovery id 2 or
3.
"""

P256_SIGNER = P256Signer(1)
"""The NIST P-256 key `1`, signing the P-256 proofs of the tests."""

P256_CONTRACT_VERIFIER_CODE = (
    Op.CALLDATACOPY(0, 34, 160)
    + Op.POP(Op.STATICCALL(Op.GAS, Spec7951.P256VERIFY, 0, 160, 160, 32))
    + Conditional(
        condition=Op.AND(
            Op.AND(
                Op.AND(
                    Op.EQ(Op.CALLDATASIZE, 194),
                    Op.EQ(Op.SHR(240, Op.CALLDATALOAD(0)), 0x2020),
                ),
                Op.EQ(Op.MLOAD(160), 1),
            ),
            Op.EQ(Op.AND(Op.SHA3(96, 64), 2**160 - 1), Op.CALLDATALOAD(2)),
        ),
        if_true=Op.STOP,
        if_false=Op.REVERT(0, 0),
    )
)
"""
A contract verifier of P-256 signatures: it accepts a 32-byte `key` and
`msg` with the proof `r || s || qx || qy` when the `P256VERIFY`
precompile confirms it over `msg` and the public key hashes to `key`,
within the pure context. No protocol verifier checks P-256 signatures.
"""

LEANSPHINCS_KEY = LeanSphincsKey(b"\x11" * 32)
"""The leanSPHINCS key grown from the seed `0x11` repeated 32 times."""

LEANSPHINCS_PUBLIC_KEY = LEANSPHINCS_KEY.public_key
"""
`LEANSPHINCS_KEY`'s public key, `PK.seed || PK.root`, which is the key of
its claims, the bytes of `LEANSPHINCS_KEY`.
"""

LEANSPHINCS_SIGNATURE = Bytes(LEANSPHINCS_KEY.sign_message(WIDE_DIGEST))
"""`LEANSPHINCS_KEY`'s signature of `WIDE_DIGEST`, its valid proof."""

assert len(LEANSPHINCS_PUBLIC_KEY) == Spec.LEANSPHINCS_PUBLIC_KEY_LENGTH
assert len(LEANSPHINCS_SIGNATURE) == Spec.LEANSPHINCS_SIGNATURE_LENGTH
assert LeanSphincsKey.message_length == Spec.LEANSPHINCS_MESSAGE_LENGTH


def _leansphincs_signature_parts() -> Dict[str, int]:
    hash_length = 20
    fors_trees, fors_height = 17, 10
    chains = 40
    parts = {
        "randomizer": 0,
        "fors_secret": hash_length,
        "fors_path": 2 * hash_length,
    }
    at = hash_length + fors_trees * (1 + fors_height) * hash_length
    for layer, height in enumerate((5, 5, 20)):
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
    40-byte message under a public key, and whether it is valid.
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
Vectors of ethereum/lean-sphincs, by name: valid signatures no standard
signer makes, and ones that a single check of the verifier rejects.
`scripts/leansphincs_vectors.py` extracts them.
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


def p256_key(proof: bytes) -> Bytes:
    """
    Return the claim `key` of the P-256 proof `r || s || qx || qy`: the
    address `keccak256(qx || qy)[12:]`, left-padded.
    """
    return Bytes(bytes(keccak256(proof[64:128])[12:]).rjust(32, b"\x00"))


def _private_key_for_s(r: int, k: int, s: int, order: int) -> int:
    """
    Return the private key whose ECDSA signature of `DIGEST` with nonce
    `k` and nonce point x-coordinate `r` has the given `s`.
    """
    z = int.from_bytes(DIGEST, "big")
    return (s * k - z) * pow(r, -1, order) % order


def secp256k1_recovered_key(v: int, r: int, s: int) -> Bytes | None:
    """
    Return the claim `key` that the signature `(v, r, s)` of `DIGEST`
    recovers, for any recovery id `v` from 0 to 3, or `None` if no public
    key recovers from it.
    """
    signature = r.to_bytes(32, "big") + s.to_bytes(32, "big") + bytes([v])
    try:
        public_key = PublicKey.from_signature_and_message(
            signature, bytes(DIGEST)
        )
    except ValueError:
        return None
    address = keccak256(public_key.format(compressed=False)[1:])[12:]
    return Bytes(bytes(address).rjust(32, b"\x00"))


def secp256k1_proof_with_s(s: int) -> Tuple[Bytes, Bytes]:
    """
    Return a claim `key` and a valid secp256k1 proof of `DIGEST` under it
    whose `s` is the given one, which the low-`s` rule must admit.
    """
    assert 0 < s <= SECP256K1N // 2
    k = 2
    nonce_point = PrivateKey(k.to_bytes(32, "big")).public_key
    compressed = nonce_point.format(compressed=True)
    r = int.from_bytes(compressed[1:], "big")
    v = compressed[0] - 2
    d = _private_key_for_s(r, k, s, SECP256K1N)
    public_key = PrivateKey(d.to_bytes(32, "big")).public_key
    address = keccak256(public_key.format(compressed=False)[1:])[12:]
    key = Bytes(bytes(address).rjust(32, b"\x00"))
    assert secp256k1_recovered_key(v, r, s) == key
    proof = bytes([v]) + r.to_bytes(32, "big") + s.to_bytes(32, "big")
    return key, Bytes(proof)


def secp256k1_recovered_proof(v: int, r: int, s: int) -> Tuple[Bytes, Bytes]:
    """
    Return the claim `key` that the signature `(v, r, s)` of `DIGEST`
    recovers and its encoded proof `v || r || s`.
    """
    key = secp256k1_recovered_key(v, r, s)
    assert key is not None
    proof = bytes([v]) + r.to_bytes(32, "big") + s.to_bytes(32, "big")
    return key, Bytes(proof)


def secp256k1_proof_with_recovery_id_2() -> Tuple[Bytes, Bytes]:
    """
    Return a claim `key` and a proof `v || r || s` of `DIGEST` that
    recovers `key` with recovery id 2 and with no other: its nonce
    point's x-coordinate is `r + N`. Only the recovery id is out of
    range.
    """
    r, s = SECP256K1_OVERFLOW_R, 1
    key, proof = secp256k1_recovered_proof(2, r, s)
    assert all(
        secp256k1_recovered_key(other, r, s) != key
        for other in range(4)
        if other != 2
    )
    return key, proof


def signed_digest(verifier: Address) -> Bytes:
    """
    Return the explicit `msg` that proofs for the protocol verifier
    `verifier` sign: `WIDE_DIGEST` for the leanSPHINCS verifier, which
    checks 40-byte messages, and `DIGEST` for the others.
    """
    if verifier == Spec.LEANSPHINCS_VERIFIER:
        return WIDE_DIGEST
    return Bytes(DIGEST)


def protocol_verifier_proof(
    verifier: Address, secp256k1_signer: EOA, **overrides: Any
) -> Frame:
    """
    Return a proof frame with a proof the protocol verifier `verifier`
    accepts: by `secp256k1_signer` for the secp256k1 verifier, and by the
    fixed key of these helpers for each other scheme. Keyword arguments
    are those of `Frame.proof`.
    """
    for signer in (secp256k1_signer, LEANSPHINCS_KEY):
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
