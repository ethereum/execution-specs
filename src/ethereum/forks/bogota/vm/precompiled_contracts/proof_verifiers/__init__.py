"""
Proof verifier precompiles of [EIP-8141], one per signature scheme the
protocol supports.

Each takes the input `key (32 bytes) || msg (32 bytes) || proof` and, if
`proof` is a valid signature of `msg` under `key`, returns the 32-byte
word 1.

Each charges its fixed cost on every input. A call that fails — because its
input is malformed or its signature invalid — halts exceptionally, consuming
all gas given to it.

[EIP-8141]: https://eips.ethereum.org/EIPS/eip-8141
"""

from ethereum_types.bytes import Bytes

from ethereum.utils.byte import left_pad_zero_bytes

from ....vm import Evm


def succeed(evm: Evm) -> None:
    """
    Return the word 1, which tells a verifier precompile's success apart
    from a call to an address without code.
    """
    evm.output = left_pad_zero_bytes(b"\x01", 32)


def address_key(address: Bytes) -> Bytes:
    """
    Return the 32-byte `key` naming the 20-byte `address`, left-padded.
    """
    return left_pad_zero_bytes(address, 32)
