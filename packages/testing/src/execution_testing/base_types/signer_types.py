"""Protocol verifiers and the interface of accounts that sign messages."""

from typing import Optional, Protocol, SupportsBytes, runtime_checkable

from .base_types import Address, Bytes, Hash

SECP256K1_VERIFIER = Address(0x81A1, label="SECP256K1_VERIFIER")
"""
Provisional address of the
[EIP-8141](https://eips.ethereum.org/EIPS/eip-8141) secp256k1 protocol
verifier, which the EIP assigns for devnets. A protocol verifier is
valid only as the verifier of a proof frame.
"""

P256_VERIFIER = Address(0x81A2, label="P256_VERIFIER")
"""Provisional address of the EIP-8141 P-256 protocol verifier."""

LEANSPHINCS_VERIFIER = Address(0x81A3, label="LEANSPHINCS_VERIFIER")
"""Provisional address of the EIP-8141 leanSPHINCS protocol verifier."""

PROOF_CLAIM_LENGTH = 64
"""Length of a proof frame's claim: `key (32 bytes) || msg (32 bytes)`."""


@runtime_checkable
class Signer(SupportsBytes, Protocol):
    """
    An account able to sign messages.

    `bytes()` of a signer gives the key that identifies it in the claim of
    an EIP-8141 proof frame, before left-padding to 32 bytes: its address
    for the secp256k1 and P-256 verifiers, the hash of its public key for
    the leanSPHINCS verifier.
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

    def sign_message(self, message: Hash) -> Bytes:
        """Sign `message` and return the raw signature bytes."""
        ...
