"""
The `LEANSPHINCS_VERIFIER` protocol verifier of [EIP-8141], which verifies
a leanSPHINCS signature of `msg` under the public key `key`.

[EIP-8141]: https://eips.ethereum.org/EIPS/eip-8141
"""

from ethereum_types.bytes import Bytes

from ethereum.crypto import lean_sphincs


def leansphincs_verifier(data: Bytes) -> bool:
    """
    Check whether the proof in `data`, the input `key || msg || proof`, is
    a leanSPHINCS signature of `msg` under the public key `key`.

    The key is the public key's 16-byte `PK.seed` followed by its 16-byte
    `PK.root`, and the proof is the signature. Every string of the
    signature's length encodes exactly one signature, and the scheme is
    strongly unforgeable, so a valid signature cannot be altered without
    the secret key.
    """
    if len(data) != 64 + lean_sphincs.SIGNATURE_LENGTH:
        return False
    return lean_sphincs.verify(data[0:32], data[32:64], data[64:])
