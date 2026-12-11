"""
The `LEANSPHINCS_VERIFIER` protocol verifier of [EIP-8141], which verifies
a leanSPHINCS signature of `msg` by the public key whose hash is `key`.

[EIP-8141]: https://eips.ethereum.org/EIPS/eip-8141
"""

from typing import Final

from ethereum_types.bytes import Bytes

from ethereum.crypto import lean_sphincs
from ethereum.crypto.hash import keccak256
from ethereum.utils.byte import right_pad_zero_bytes

LEANSPHINCS_PROOF_LENGTH: Final[int] = (
    lean_sphincs.PUBLIC_KEY_LENGTH + lean_sphincs.SIGNATURE_LENGTH
)
"""
Length of a `LEANSPHINCS_VERIFIER` proof: `pk || signature`.
"""


def leansphincs_verifier(data: Bytes) -> bool:
    """
    Check whether the proof in `data`, the input `key || msg || proof`, is
    a leanSPHINCS signature of `msg` by the public key whose hash is
    `key`.

    The proof is `pk || signature`. A public key `pk`, the scheme's
    `PK.seed || PK.root`, is longer than `key`, so the claim names its
    hash, `keccak256(pk)`, and the proof carries the public key itself.
    The scheme signs messages longer than `msg`, so the signed message is
    `msg` followed by zero bytes. Every string of the signature's length
    encodes exactly one signature, and the scheme is strongly unforgeable,
    so a valid signature cannot be altered without the secret key.
    """
    if len(data) != 64 + LEANSPHINCS_PROOF_LENGTH:
        return False
    key = data[0:32]
    msg = data[32:64]
    public_key = data[64 : 64 + lean_sphincs.PUBLIC_KEY_LENGTH]
    signature = data[64 + lean_sphincs.PUBLIC_KEY_LENGTH :]

    if key != keccak256(public_key):
        return False

    message = right_pad_zero_bytes(msg, lean_sphincs.MESSAGE_LENGTH)
    return lean_sphincs.verify(public_key, message, signature)
