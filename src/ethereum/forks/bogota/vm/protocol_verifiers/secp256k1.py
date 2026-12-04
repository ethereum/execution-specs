"""
The `SECP256K1_VERIFIER` protocol verifier of [EIP-8141], which verifies a
secp256k1 signature of `msg` by the address `key`.

[EIP-8141]: https://eips.ethereum.org/EIPS/eip-8141
"""

from typing import Final

from ethereum_types.bytes import Bytes
from ethereum_types.numeric import U256

from ethereum.crypto.elliptic_curve import SECP256K1N, secp256k1_recover
from ethereum.crypto.hash import Hash32, keccak256
from ethereum.exceptions import InvalidSignatureError

from . import address_key

SECP256K1_PROOF_LENGTH: Final[int] = 65
"""
Length of a `SECP256K1_VERIFIER` proof: `v || r || s`.
"""


def secp256k1_verifier(data: Bytes) -> bool:
    """
    Check whether the proof in `data`, the input `key || msg || proof`, is
    a secp256k1 signature of `msg` by the address `key`.

    The proof is `v || r || s`: `v` is the recovery id, 0 or 1, and `r`
    and `s` must be canonical, with low `s` per [EIP-2], so each
    signature has one encoding.

    [EIP-2]: https://eips.ethereum.org/EIPS/eip-2
    """
    if len(data) != 64 + SECP256K1_PROOF_LENGTH:
        return False
    key = data[0:32]
    msg = Hash32(data[32:64])
    v = U256(data[64])
    r = U256.from_be_bytes(data[65:97])
    s = U256.from_be_bytes(data[97:129])

    if v > U256(1):
        return False
    if r == U256(0) or r >= SECP256K1N:
        return False
    if s == U256(0) or s > SECP256K1N // U256(2):
        return False

    try:
        public_key = secp256k1_recover(r, s, v, msg)
    except InvalidSignatureError:
        return False

    return key == address_key(keccak256(public_key)[12:32])
