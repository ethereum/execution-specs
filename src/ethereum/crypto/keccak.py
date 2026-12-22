"""
The Keccak-f[1600] permutation of [FIPS 202].

Every hash function of the Keccak family, [`keccak256`] included, is a
[sponge] around this one permutation. The sponge mixes a block of input into
part of the state, permutes the whole state, and repeats; once the input is
exhausted it reads its output from the state in the same way. The family's
members differ only in how much of the state they expose to input and output,
and in how they pad the input.

The state is a five by five array of 64-bit **lanes**. Each round of
[`keccak_f1600`] applies the five step mappings of the standard, θ, ρ, π, χ,
and ι, in that order.

[FIPS 202]: https://csrc.nist.gov/pubs/fips/202/final
[sponge]: https://en.wikipedia.org/wiki/Sponge_function
[`keccak256`]: ref:ethereum.crypto.hash.keccak256
[`keccak_f1600`]: ref:ethereum.crypto.keccak.keccak_f1600
"""

import struct
from typing import Final, List, Tuple

from ethereum_types.bytes import Bytes

STATE_BYTES: Final[int] = 200
"""
Size of the permutation's state, in bytes.
"""

LANE_BITS: Final[int] = 64
"""
Size of one lane of the state, in bits.
"""

LANE_MASK: Final[int] = 2**LANE_BITS - 1
"""
Mask that truncates an integer to one lane.
"""

ROTATION_OFFSETS: Final[Tuple[int, ...]] = (
    *(0, 1, 62, 28, 27),
    *(36, 44, 6, 55, 20),
    *(3, 10, 43, 25, 39),
    *(41, 45, 15, 21, 8),
    *(18, 2, 61, 56, 14),
)
"""
Distance by which ρ rotates each lane, where the lane at column `x` and row
`y` has index `x + 5 * y`.
"""

ROUND_CONSTANTS: Final[Tuple[int, ...]] = (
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
"""
Constant that ι adds to the first lane, for each round.
"""


def rotate_left(lane: int, distance: int) -> int:
    """
    Rotate the bits of `lane` by `distance` towards the most significant bit.
    """
    return ((lane << distance) | (lane >> (LANE_BITS - distance))) & LANE_MASK


def keccak_f1600(state: Bytes) -> Bytes:
    """
    Apply every round of the Keccak-f[1600] permutation to `state`.

    The bytes of `state` hold the lanes row by row, each in little-endian
    order.
    """
    assert len(state) == STATE_BYTES
    lanes: List[int] = list(struct.unpack("<25Q", state))

    for round_constant in ROUND_CONSTANTS:
        # θ: add to each lane the parities of two nearby columns.
        parity = [
            lanes[x]
            ^ lanes[x + 5]
            ^ lanes[x + 10]
            ^ lanes[x + 15]
            ^ lanes[x + 20]
            for x in range(5)
        ]
        effect = [
            parity[(x - 1) % 5] ^ rotate_left(parity[(x + 1) % 5], 1)
            for x in range(5)
        ]

        # ρ and π: rotate each lane, and move it to its new position.
        moved = [0] * 25
        for y in range(5):
            for x in range(5):
                moved[y + 5 * ((2 * x + 3 * y) % 5)] = rotate_left(
                    lanes[x + 5 * y] ^ effect[x], ROTATION_OFFSETS[x + 5 * y]
                )

        # χ: combine each lane with the next two lanes of its row.
        for y in range(0, 25, 5):
            for x in range(5):
                lanes[x + y] = moved[x + y] ^ (
                    ~moved[(x + 1) % 5 + y] & moved[(x + 2) % 5 + y]
                )

        # ι: break the symmetry between rounds.
        lanes[0] ^= round_constant

    return Bytes(struct.pack("<25Q", *lanes))
