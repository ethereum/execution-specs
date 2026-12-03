"""
The `P256_VERIFIER` protocol verifier of [EIP-8141], which verifies a P-256
signature of `msg` by the public key whose address is `key`.

[EIP-8141]: https://eips.ethereum.org/EIPS/eip-8141
"""

from typing import Final

from ethereum_types.bytes import Bytes
from ethereum_types.numeric import U256

from ethereum.crypto.elliptic_curve import (
    SECP256R1N,
    SECP256R1P,
    is_on_curve_secp256r1,
    secp256r1_verify,
)
from ethereum.crypto.hash import Hash32, keccak256
from ethereum.exceptions import InvalidSignatureError

from . import address_key

P256_PROOF_LENGTH: Final[int] = 128
"""
Length of a `P256_VERIFIER` proof: `r || s || qx || qy`.
"""


def p256_verifier(data: Bytes) -> bool:
    """
    Check whether the proof in `data`, the input `key || msg || proof`, is
    a P-256 signature of `msg` by the public key whose address is `key`.

    The proof is `r || s || qx || qy`, and the address of the public key
    is `keccak256(qx || qy)[12:]`. `r` and `s` must be canonical, with low
    `s`, so each signature has one encoding; the signature must otherwise
    pass `P256VERIFY`.
    """
    if len(data) != 64 + P256_PROOF_LENGTH:
        return False
    key = data[0:32]
    msg = Hash32(data[32:64])
    r = U256.from_be_bytes(data[64:96])
    s = U256.from_be_bytes(data[96:128])
    qx = U256.from_be_bytes(data[128:160])
    qy = U256.from_be_bytes(data[160:192])

    # P256VERIFY accepts a high `s`, so the low-`s` rule that gives each
    # signature one encoding is checked here.
    if r == U256(0) or r >= SECP256R1N:
        return False
    if s == U256(0) or s > SECP256R1N // U256(2):
        return False
    if key != address_key(keccak256(data[128:192])[12:32]):
        return False

    # The checks of P256VERIFY on the public key.
    if qx >= SECP256R1P or qy >= SECP256R1P:
        return False
    if qx == U256(0) and qy == U256(0):
        return False
    if not is_on_curve_secp256r1(qx, qy):
        return False

    try:
        secp256r1_verify(r, s, qx, qy, msg)
    except InvalidSignatureError:
        return False

    return True
