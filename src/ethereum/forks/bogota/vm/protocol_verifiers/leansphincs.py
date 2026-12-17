"""
The `LEANSPHINCS_VERIFIER` protocol verifier of [EIP-8141], which verifies
a leanSPHINCS signature of `msg` by the public key `key`.

[EIP-8141]: https://eips.ethereum.org/EIPS/eip-8141
"""

from typing import Final

from ethereum_types.bytes import Bytes

from ethereum.crypto import lean_sphincs
from ethereum.utils.byte import right_pad_zero_bytes

LEANSPHINCS_PROOF_LENGTH: Final[int] = lean_sphincs.SIGNATURE_LENGTH
"""
Length of a `LEANSPHINCS_VERIFIER` proof: the signature.
"""

LEANSPHINCS_CLAIM_LENGTHS: Final[Bytes] = Bytes(
    [lean_sphincs.PUBLIC_KEY_LENGTH, 32]
)
"""
The two length bytes leading every claim this verifier accepts: a key
that is a whole public key, and a 32-byte message.
"""


def leansphincs_verifier(data: Bytes) -> bool:
    """
    Check whether the proof in `data`, the input `k || m || key || msg ||
    proof`, is a leanSPHINCS signature of `msg` by the public key `key`.

    The verifier accepts only a `key` that is a public key, the scheme's
    `PK.seed || PK.root`, and a 32-byte `msg`. The proof is the signature.
    The scheme signs messages longer than `msg`, so the signed message is
    `msg` followed by zero bytes. Every string of the signature's length
    encodes exactly one signature, and the scheme is strongly
    unforgeable, so a valid signature cannot be altered without the
    secret key.
    """
    key_start = len(LEANSPHINCS_CLAIM_LENGTHS)
    msg_start = key_start + lean_sphincs.PUBLIC_KEY_LENGTH
    proof_start = msg_start + 32
    if len(data) != proof_start + LEANSPHINCS_PROOF_LENGTH:
        return False
    if data[:key_start] != LEANSPHINCS_CLAIM_LENGTHS:
        return False
    public_key = data[key_start:msg_start]
    msg = data[msg_start:proof_start]
    signature = data[proof_start:]

    message = right_pad_zero_bytes(msg, lean_sphincs.MESSAGE_LENGTH)
    return lean_sphincs.verify(public_key, message, signature)
