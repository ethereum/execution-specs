"""Defines spec constants and input types for the ECRECOVER precompile."""

from dataclasses import dataclass, fields
from typing import Self

from execution_testing import EOA, Address, BytesConcatenation, Hash


@dataclass(frozen=True)
class EcrecoverInput(BytesConcatenation):
    """
    ECRECOVER precompile input: 32-byte message hash, 32-byte v, 32-byte r,
    32-byte s — concatenated big-endian (128 bytes total).
    """

    msg_hash: int
    v: int
    r: int
    s: int

    def __bytes__(self) -> bytes:
        """Convert input to bytes."""
        return b"".join(
            x.to_bytes(32, byteorder="big")
            for x in (self.msg_hash, self.v, self.r, self.s)
        )

    @classmethod
    def size(cls) -> int:
        """Return the size of an input: one 32-byte word per field."""
        return 32 * len(fields(cls))

    @classmethod
    def signature_size(cls) -> int:
        """Return the size of the `v`, `r` and `s` words of an input."""
        return cls.size() - Hash.byte_length

    @classmethod
    def signed(cls, signer: EOA, msg_hash: Hash) -> Self:
        """Return the input carrying the signature of `signer` on a hash."""
        v, r, s = signer.sign_digest(msg_hash)
        return cls(msg_hash=int.from_bytes(msg_hash), v=v, r=r, s=s)


class Spec:
    """Parameters for the frontier precompiles."""

    ECRECOVER = Address(0x01)
    SECP256K1N = (
        0xFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFEBAAEDCE6AF48A03BBFD25E8CD0364141
    )
    """Order of the secp256k1 group, the bound on a valid `r` and `s`."""
    SHA256 = Address(0x02)
    RIPEMD160 = Address(0x03)
