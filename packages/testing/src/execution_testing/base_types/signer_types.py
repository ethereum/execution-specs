"""Protocol verifiers and the interface of accounts that sign messages."""

from typing import Optional, Protocol, SupportsBytes, runtime_checkable

from .base_types import Address, Bytes
from .conversions import BytesConvertible

SECP256K1_VERIFIER = Address(0x81A1, label="SECP256K1_VERIFIER")
"""
Provisional address of the
[EIP-8141](https://eips.ethereum.org/EIPS/eip-8141) secp256k1 protocol
verifier, which the EIP assigns for devnets. A protocol verifier is
valid only as the verifier of a proof frame.
"""

LEANSPHINCS_VERIFIER = Address(0x81A3, label="LEANSPHINCS_VERIFIER")
"""Provisional address of the EIP-8141 leanSPHINCS protocol verifier."""

MIN_CLAIM_FIELD_LENGTH = 32
"""Minimum length of the `key` and of the `msg` of a proof frame's claim."""

MAX_CLAIM_FIELD_LENGTH = 64
"""Maximum length of the `key` and of the `msg` of a proof frame's claim."""

MIN_CLAIM_LENGTH = 2 + 2 * MIN_CLAIM_FIELD_LENGTH
"""Length of the shortest claim, both length bytes included."""

MAX_CLAIM_LENGTH = 2 + 2 * MAX_CLAIM_FIELD_LENGTH
"""Length of the longest claim, both length bytes included."""


def encode_claim(key: BytesConvertible, msg: BytesConvertible) -> Bytes:
    """
    Return the claim `k || m || key || msg` of an EIP-8141 proof frame,
    where the bytes `k` and `m` give the lengths of `key` and `msg`.
    """
    key_bytes = Bytes(key)
    msg_bytes = Bytes(msg)
    return Bytes(
        bytes([len(key_bytes), len(msg_bytes)]) + key_bytes + msg_bytes
    )


def claim_length(data: BytesConvertible) -> int:
    """
    Return the length of the claim leading a proof frame's `data`, as its
    two length bytes give it, both included.

    The lengths are not checked, so a malformed claim still splits from
    its proof the way the claim's own length bytes say, at most at the
    end of `data`.
    """
    data_bytes = Bytes(data)
    if len(data_bytes) < 2:
        return len(data_bytes)
    return min(len(data_bytes), 2 + data_bytes[0] + data_bytes[1])


@runtime_checkable
class Signer(SupportsBytes, Protocol):
    """
    An account able to sign messages.

    `bytes()` of a signer gives the key that identifies it in the claim of
    an EIP-8141 proof frame: its address, which the claim left-pads to 32
    bytes, for the secp256k1 verifier, and its public key for the
    leanSPHINCS verifier.
    """

    @property
    def proof_verifier(self) -> Optional[Address]:
        """
        Return the protocol verifier that checks this signer's
        signatures, or `None` if none does.
        """
        ...

    @property
    def signature_length(self) -> int:
        """Return the length of the bytes returned by `sign_message`."""
        ...

    @property
    def message_length(self) -> int:
        """
        Return the length of the messages this signer signs, the `msg` of
        its claims.
        """
        ...

    def sign_message(self, message: bytes) -> Bytes:
        """
        Sign `message`, of `message_length` bytes, and return the raw
        signature bytes.
        """
        ...
