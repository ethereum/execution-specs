"""Helpers for the EIP-8563 tests."""

from dataclasses import dataclass

from execution_testing import Bytecode, Op, Storage, ceiling_division

from .spec import Spec


@dataclass(frozen=True)
class Vector:
    """A state of the permutation, and what it permutes to."""

    state: bytes
    permuted: bytes

    def __post_init__(self) -> None:
        """Check that both sides are whole states."""
        assert len(self.state) == Spec.STATE_SIZE
        assert len(self.permuted) == Spec.STATE_SIZE


# Vector 1 of the EIP.
ZERO = Vector(
    state=bytes(Spec.STATE_SIZE),
    permuted=bytes.fromhex(
        "e7dde140798f25f18a47c033f9ccd584eea95aa61e2698d54d49806f304715bd"
        "57d05362054e288bd46f8e7f2da497ffc44746a4a0e5fe90762e19d60cda5b8c"
        "9c05191bf7a630ad64fc8fd0b75a933035d617233fa95aeb0321710d26e6a6a9"
        "5f55cfdb167ca58126c84703cd31b8439f56a5111a2ff20161aed9215a63e505"
        "f270c98cf2febe641166c47b95703661cb0ed04f555a7cb8c832cf1c8ae83e8c"
        "14263aae22790c94e409c5a224f94118c26504e72635f5163ba1307fe944f675"
        "49a2ec5c7bfff1ea"
    ),
)

EMPTY_BLOCK_SIZE = 136
"""Size of the padded message in `EMPTY_BLOCK`; only zeros follow it."""

# Vector 2 of the EIP: the padded empty message of SHA3-256.
EMPTY_BLOCK = Vector(
    state=(b"\x06" + bytes(EMPTY_BLOCK_SIZE - 2) + b"\x80").ljust(
        Spec.STATE_SIZE, b"\x00"
    ),
    permuted=bytes.fromhex(
        "a7ffc6f8bf1ed76651c14756a061d662f580ff4de43b49fa82d80a4b80f8434a"
        "5266beb7346bf3e26695ccca215987ff89bab376577bd9803b316afc55bdde28"
        "cc8ee4f1193dac03e934e4c1ec3a1978791ee8af23a987c2331f6001e34a6821"
        "5fe7099e467e2e28b8b682c2d21e7dd14e43afadd2e050f0b089a96afbf67553"
        "1ef1fa3260b9c6c2b2a155f0d34d6863b2c28e988b3908d926d30b3e90103f91"
        "1798474d6634fc3358de8f071a5c712b79973651927c0b145eebbdaaa7437385"
        "e5707bfb0e6e1392"
    ),
)

# Every byte differs, so reading or writing the lanes in another order, or
# the bytes of a lane in big-endian order, changes the result.
COUNTING = Vector(
    state=bytes(range(Spec.STATE_SIZE)),
    permuted=bytes.fromhex(
        "fa7cd5daf5912812212976dca7e5f8b85eb775028c0fac8f354531749603ee47"
        "2c968ccb6da8d417b03c44b52aa77f0e3e28316bd1b6afec0951bc08349203cc"
        "3b02e51d94da62f8089cc4f26e9db6950617ce9eb7ac23551ade78fc246e0024"
        "b2da19b0063e0b29b4d12feb2e41b8e354b6c72c41aaad31e4b7444ba9bae521"
        "9d035c958e81dc79435d3151bdc41ce4c240fde4fca03e7cea6178360d35df0d"
        "2af32cf3a30bca92ddcc77c5026789a3dea9bcdae5c2c76f59410ff65684a10f"
        "16ae0fe3d4810807"
    ),
)

ONES = Vector(
    state=b"\xff" * Spec.STATE_SIZE,
    permuted=bytes.fromhex(
        "c41768ba1bf2009f785eaf210daaf5cd975b0924bf9a53d628820f010af3b68b"
        "1d334705ba11f7f02f18eb580533444f7c2055909db7132290b44fca555b5eeb"
        "d4b599a281ebfa0b48ed651a4f925d9eb3bfb733c550460005abd7844b45addd"
        "2129e80365e53cf0608672c6922e44ced3dc7db3e4e59c1a0e6fea7ce2603bf6"
        "adbf65a6fcc74ccc5d28a254ba4ecf4013423042f1f125279badfbe67d324d55"
        "c2bdc8cb266a8619f5c702af8fc2c3e8ae65a612351fbcc6ce86dca5f131a8ca"
        "b0b9a41ce9af823f"
    ),
)

# The most significant bit of the last lane, which no sponge of the FIPS 202
# functions writes to.
LAST_BIT = Vector(
    state=bytes(Spec.STATE_SIZE - 1) + b"\x80",
    permuted=bytes.fromhex(
        "61601e9ffb49435b4b105fd94332e8e48d41733e0f777d9a620b683500549cb9"
        "e0f0554934500c115e38d3937537d0db46c4ecd79bf92eeb0aaa473f27992d26"
        "2275154450ab793af3a71c1f9351b0792902be49281ceddcc74dba294b2cb136"
        "f088908115a7dfaf59ecc63d52b24cfe5655ab8711490df236b44c5e61d5faa2"
        "216a499a892369d61635d5a04e40cfa21d4b4ea7eab308b9d48492847eee55a9"
        "f3aaf88071ef4602804721443481cf86b18f37daaec2a9d1b99bc37b4fe302e5"
        "c9574099f26d50cf"
    ),
)

LOAD_CALLDATA = Op.CALLDATACOPY(0, 0, Op.CALLDATASIZE)
"""Copy all of the calldata to the start of memory."""


def words(data: bytes) -> list[int]:
    """Split `data` into words, the last one padded with zeros."""
    return [
        int.from_bytes(data[start : start + 32].ljust(32, b"\x00"), "big")
        for start in range(0, len(data), 32)
    ]


def store_memory(storage: Storage, expected: bytes) -> Bytecode:
    """Store the first words of memory, which should hold `expected`."""
    code = Bytecode()
    for index, word in enumerate(words(expected)):
        code += Op.SSTORE(storage.store_next(word), Op.MLOAD(32 * index))
    return code


def expanded_memory_size(offset: int, memory_size: int = 0) -> int:
    """Return the size of memory after permuting the state at `offset`."""
    end = offset + Spec.STATE_SIZE
    return max(memory_size, 32 * ceiling_division(end, 32))
