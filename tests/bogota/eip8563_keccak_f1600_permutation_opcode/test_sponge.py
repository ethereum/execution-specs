"""
Tests for hash functions built on the `KECCAKF1600` instruction of
[EIP-8563: Keccak-f[1600] Permutation Opcode](https://eips.ethereum.org/EIPS/eip-8563).

The contracts run the sponge of a Keccak hash function in EVM code: they
XOR each padded block of the message into the state and permute it, which
chains one permutation into the next.
"""

import hashlib
from dataclasses import dataclass
from typing import Callable

import pytest
from execution_testing import (
    Account,
    Alloc,
    Bytecode,
    Op,
    StateTestFiller,
    Storage,
    Transaction,
    keccak256,
)

from .helpers import store_memory, words
from .spec import Spec, ref_spec_8563

REFERENCE_SPEC_GIT_PATH = ref_spec_8563.git_path
REFERENCE_SPEC_VERSION = ref_spec_8563.version

pytestmark = pytest.mark.valid_from("EIP8563")


@dataclass(frozen=True)
class HashFunction:
    """A hash function that is a sponge around the permutation."""

    rate: int
    """Size of the blocks that the sponge absorbs."""
    suffix: int
    """First byte of the padding, which separates the functions."""
    digest: Callable[[bytes], bytes]
    """Return the digest from an implementation other than the EVM's."""

    def blocks(self, message: bytes) -> list[bytes]:
        """Pad `message` and split it into blocks."""
        padded = bytearray(message + bytes([self.suffix]))
        padded += bytes(-len(padded) % self.rate)
        # Falls on the suffix itself when one byte of padding is left.
        padded[-1] |= 0x80
        return [
            bytes(padded[start : start + self.rate])
            for start in range(0, len(padded), self.rate)
        ]


KECCAK_256 = HashFunction(136, 0x01, lambda m: bytes(keccak256(m)))
SHA3_256 = HashFunction(136, 0x06, lambda m: hashlib.sha3_256(m).digest())
SHA3_512 = HashFunction(72, 0x06, lambda m: hashlib.sha3_512(m).digest())
SHAKE_128 = HashFunction(168, 0x1F, lambda m: hashlib.shake_128(m).digest(32))
SHAKE_256 = HashFunction(136, 0x1F, lambda m: hashlib.shake_256(m).digest(64))


def absorb(block: bytes) -> Bytecode:
    """XOR `block` into the state at the start of memory and permute it."""
    code = Bytecode()
    for index, word in enumerate(words(block)):
        code += Op.MSTORE(32 * index, Op.XOR(Op.MLOAD(32 * index), word))
    return code + Op.KECCAKF1600(0)


@pytest.mark.parametrize(
    "hash_function",
    [
        pytest.param(KECCAK_256, id="keccak_256"),
        pytest.param(SHA3_256, id="sha3_256"),
        pytest.param(SHA3_512, id="sha3_512"),
        pytest.param(SHAKE_128, id="shake_128"),
        pytest.param(SHAKE_256, id="shake_256"),
    ],
)
@pytest.mark.parametrize(
    "rates,extra",
    [
        pytest.param(0, 0, id="empty_message"),
        pytest.param(1, -1, id="one_byte_of_padding"),
        pytest.param(1, 0, id="whole_block"),
        pytest.param(2, 28, id="three_blocks"),
    ],
)
def test_sponge(
    state_test: StateTestFiller,
    pre: Alloc,
    hash_function: HashFunction,
    rates: int,
    extra: int,
) -> None:
    """
    Test that a sponge around `KECCAKF1600` computes the digest of each
    hash function of the Keccak family.
    """
    message = bytes(i % 251 for i in range(rates * hash_function.rate + extra))
    blocks = hash_function.blocks(message)
    assert len(blocks) == rates + (extra >= 0)

    storage = Storage()
    contract = pre.deploy_contract(
        sum((absorb(block) for block in blocks), Bytecode())
        + store_memory(storage, hash_function.digest(message)),
        storage=storage.canary(),
    )

    tx = Transaction(to=contract, sender=pre.fund_eoa())

    state_test(pre=pre, post={contract: Account(storage=storage)}, tx=tx)


@pytest.mark.parametrize("message_size", [0, 135, 136, 300])
def test_sponge_matches_keccak256_opcode(
    state_test: StateTestFiller,
    pre: Alloc,
    message_size: int,
) -> None:
    """
    Test that the Keccak-256 sponge and `KECCAK256` agree in one frame, at
    the message sizes the EIP names.
    """
    message = bytes(i % 251 for i in range(message_size))
    digest = int.from_bytes(keccak256(message), "big")

    storage = Storage()
    contract = pre.deploy_contract(
        sum((absorb(b) for b in KECCAK_256.blocks(message)), Bytecode())
        + Op.SSTORE(storage.store_next(digest, "sponge"), Op.MLOAD(0))
        + Op.CALLDATACOPY(Spec.STATE_SIZE, 0, Op.CALLDATASIZE)
        + Op.SSTORE(
            storage.store_next(digest, "opcode"),
            Op.SHA3(Spec.STATE_SIZE, Op.CALLDATASIZE),
        ),
        storage=storage.canary(),
    )

    tx = Transaction(to=contract, data=message, sender=pre.fund_eoa())

    state_test(pre=pre, post={contract: Account(storage=storage)}, tx=tx)
