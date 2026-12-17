"""
Cryptographic Hash Functions.

.. contents:: Table of Contents
    :backlinks: none
    :local:

Introduction
------------

Cryptographic hashing functions.
"""

import hashlib
from typing import Final, List

from Crypto.Hash import keccak as _pycryptodome_keccak
from ethereum_types.bytes import Bytes32, Bytes64, FixedBytes

Hash32 = Bytes32
Hash64 = Bytes64


class Hash40(FixedBytes):
    """
    Byte array of exactly forty elements, the output of [`keccak40`].

    [`keccak40`]: ref:ethereum.crypto.hash.keccak40
    """

    LENGTH = 40
    """
    Number of bytes in each instance of this class.
    """


def _hashlib_has_keccak() -> bool:
    """Return `True` if `hashlib` can compute pre-NIST Keccak digests."""
    try:
        hashlib.new("keccak-256", b"")
    except ValueError:
        return False
    return True


# Decide once at import time whether to dispatch to hashlib (linked OpenSSL)
# or to pycryptodome's bundled implementation. OpenSSL only gained
# default-provider Keccak in 3.2.0 (Nov 2023); LTS 3.0.x and 3.1.x (still
# shipped by Debian 12, RHEL 9, etc.) do not provide it. We probe with
# `hashlib.new()` because `hashlib.algorithms_available` omits some
# OpenSSL-provider digests on common builds (e.g. python-build-standalone /
# uv-managed CPython on OpenSSL 3.5.x), yielding false negatives.
_USE_HASHLIB = _hashlib_has_keccak()


if _USE_HASHLIB:

    def _keccak256_digest(buffer: bytes | bytearray) -> bytes:
        return hashlib.new("keccak-256", buffer).digest()

    def _keccak512_digest(buffer: bytes | bytearray) -> bytes:
        return hashlib.new("keccak-512", buffer).digest()
else:

    def _keccak256_digest(buffer: bytes | bytearray) -> bytes:
        return (
            _pycryptodome_keccak.new(digest_bits=256).update(buffer).digest()
        )

    def _keccak512_digest(buffer: bytes | bytearray) -> bytes:
        return (
            _pycryptodome_keccak.new(digest_bits=512).update(buffer).digest()
        )


def keccak256(buffer: bytes | bytearray) -> Hash32:
    """
    Computes the keccak256 hash of the input `buffer`.

    Parameters
    ----------
    buffer :
        Input for the hashing function.

    Returns
    -------
    hash : `ethereum.base_types.Hash32`
        Output of the hash function.

    """
    return Hash32(_keccak256_digest(buffer))


def keccak512(buffer: bytes | bytearray) -> Hash64:
    """
    Computes the keccak512 hash of the input `buffer`.

    Parameters
    ----------
    buffer :
        Input for the hashing function.

    Returns
    -------
    hash : `ethereum.base_types.Hash32`
        Output of the hash function.

    """
    return Hash64(_keccak512_digest(buffer))


KECCAK256_RATE: Final[int] = 136
"""
Number of bytes the sponge of [`keccak256`] absorbs per permutation, which
leaves it a capacity of twice its digest length.

[`keccak256`]: ref:ethereum.crypto.hash.keccak256
"""

_KECCAK_ROUND_CONSTANTS: Final = (
    0x0000000000000001,
    0x0000000000008082,
    0x800000000000808A,
    0x8000000080008000,
    0x000000000000808B,
    0x0000000080000001,
    0x8000000080008081,
    0x8000000000008009,
    0x000000000000008A,
    0x0000000000000088,
    0x0000000080008009,
    0x000000008000000A,
    0x000000008000808B,
    0x800000000000008B,
    0x8000000000008089,
    0x8000000000008003,
    0x8000000000008002,
    0x8000000000000080,
    0x000000000000800A,
    0x800000008000000A,
    0x8000000080008081,
    0x8000000000008080,
    0x0000000080000001,
    0x8000000080008008,
)

# Rotation offset of the lane at column `x` and row `y`, as
# `_KECCAK_ROTATIONS[x][y]`.
_KECCAK_ROTATIONS: Final = (
    (0, 36, 3, 41, 18),
    (1, 44, 10, 45, 2),
    (62, 6, 43, 15, 61),
    (28, 55, 25, 21, 56),
    (27, 20, 39, 8, 14),
)

_LANE_MASK: Final = (1 << 64) - 1


def _rotate_lane(lane: int, offset: int) -> int:
    return ((lane << offset) | (lane >> (64 - offset))) & _LANE_MASK


def _keccak_f1600(lanes: List[int]) -> None:
    """
    Apply the Keccak-f[1600] permutation in place to the 25 lanes of the
    sponge state, where the lane at column `x` and row `y` is at index
    `x + 5 * y`.
    """
    for round_constant in _KECCAK_ROUND_CONSTANTS:
        # θ: mix each lane with the parities of two neighbouring columns.
        parities = [
            lanes[x]
            ^ lanes[x + 5]
            ^ lanes[x + 10]
            ^ lanes[x + 15]
            ^ lanes[x + 20]
            for x in range(5)
        ]
        for x in range(5):
            mix = parities[(x - 1) % 5] ^ _rotate_lane(
                parities[(x + 1) % 5], 1
            )
            for y in range(5):
                lanes[x + 5 * y] ^= mix

        # ρ and π: rotate each lane and move it to a new position.
        moved = [0] * 25
        for x in range(5):
            for y in range(5):
                moved[y + 5 * ((2 * x + 3 * y) % 5)] = _rotate_lane(
                    lanes[x + 5 * y], _KECCAK_ROTATIONS[x][y]
                )

        # χ: combine each lane with the next two lanes of its row.
        for x in range(5):
            for y in range(5):
                lanes[x + 5 * y] = moved[x + 5 * y] ^ (
                    ~moved[(x + 1) % 5 + 5 * y] & moved[(x + 2) % 5 + 5 * y]
                )

        # ι: break the symmetry between rounds.
        lanes[0] ^= round_constant


def keccak40(buffer: bytes | bytearray) -> Hash40:
    """
    Compute the first forty bytes that the sponge of [`keccak256`] squeezes
    out after absorbing `buffer`.

    The sponge pads `buffer` exactly as [`keccak256`] does, absorbs it with
    the same rate, and reads the same state, so the first 32 bytes of the
    result are the [`keccak256`] digest of `buffer`. The rate exceeds forty
    bytes, so the remaining eight bytes come from the same final state,
    with no further permutation.

    [`keccak256`]: ref:ethereum.crypto.hash.keccak256
    """
    padded = bytearray(buffer) + b"\x01"
    padded += bytes(-len(padded) % KECCAK256_RATE)
    padded[-1] ^= 0x80

    lanes = [0] * 25
    for start in range(0, len(padded), KECCAK256_RATE):
        block = padded[start : start + KECCAK256_RATE]
        for index in range(KECCAK256_RATE // 8):
            lanes[index] ^= int.from_bytes(
                block[8 * index : 8 * index + 8], "little"
            )
        _keccak_f1600(lanes)

    output = b"".join(lane.to_bytes(8, "little") for lane in lanes[:5])
    return Hash40(output[: Hash40.LENGTH])
