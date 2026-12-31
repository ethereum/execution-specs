"""
Merkleize objects with [Simple Serialize (SSZ)][ssz].

An SSZ object is identified by its _root_, the `hash_tree_root` of the SSZ
specification: the root of a binary tree whose leaves hold the object's
contents. A proof that one part of the object belongs to it, such as a single
frame of a transaction, then needs only the nodes beside that part's path to
the root.

The leaves and nodes here are the forty byte outputs of [`shake256`], the
`Hasher.shake256_320` of [EIP-8526]. Objects are Merkleized and never
serialized, so there are no SSZ types to declare. Instead, each function
computes the root of one kind of object from the roots of its parts, and the
root of a small basic value is the value itself, padded to a full leaf.

[ssz]: https://github.com/ethereum/consensus-specs/blob/master/ssz/simple-serialize.md
[EIP-8526]: https://eips.ethereum.org/EIPS/eip-8526
[`shake256`]: ref:ethereum.crypto.hash.shake256
"""  # noqa: E501

from typing import Final, Sequence

from ethereum_types.bytes import Bytes, Bytes4
from ethereum_types.numeric import Unsigned

from ethereum.crypto.hash import Hash40, shake256

BYTES_PER_CHUNK: Final[int] = Hash40.LENGTH
"""
Length, in bytes, of every leaf and node of a tree.
"""

EMPTY_CHUNK: Final[Hash40] = Hash40(bytes(BYTES_PER_CHUNK))
"""
The chunk standing for an absent leaf or an empty tree.
"""

SIGNING_PREFIX: Final[Bytes] = b"\x81"
"""
First byte of the preimage of a [`signing_hash`], which no other signed data
hashed with [`shake256`] starts with. [EIP-6493] calls it
`SHAKE256_320_SSZ_SIGNING_PREFIX`.

[`signing_hash`]: ref:ethereum.utils.ssz.signing_hash
[`shake256`]: ref:ethereum.crypto.hash.shake256
[EIP-6493]: https://eips.ethereum.org/EIPS/eip-6493
"""


def to_chunk(data: bytes) -> Hash40:
    """
    Pad `data` on the right with zeros to a full chunk.
    """
    assert len(data) <= BYTES_PER_CHUNK
    return Hash40(data.ljust(BYTES_PER_CHUNK, b"\x00"))


def hash_nodes(left: Hash40, right: Hash40) -> Hash40:
    """
    Compute the parent of two nodes.
    """
    return Hash40(shake256(left + right, BYTES_PER_CHUNK))


def merkleize(chunks: Sequence[Hash40], limit: int) -> Hash40:
    """
    Compute the root of the binary tree over `chunks`, with empty chunks in
    place of those missing up to `limit`, a power of two.
    """
    assert len(chunks) <= limit
    nodes = list(chunks) + [EMPTY_CHUNK] * (limit - len(chunks))
    while len(nodes) > 1:
        nodes = [
            hash_nodes(nodes[i], nodes[i + 1]) for i in range(0, len(nodes), 2)
        ]
    return nodes[0]


def merkleize_progressive(
    chunks: Sequence[Hash40], num_leaves: int = 1
) -> Hash40:
    """
    Compute the root of the progressive tree over `chunks`.

    A progressive tree ([EIP-7916]) is a chain of binary trees, each with
    room for four times the leaves of the one before it. It has no limit,
    and a chunk keeps its position in the tree as others are appended.

    [EIP-7916]: https://eips.ethereum.org/EIPS/eip-7916
    """
    if len(chunks) == 0:
        return EMPTY_CHUNK
    return hash_nodes(
        merkleize(chunks[:num_leaves], num_leaves),
        merkleize_progressive(chunks[num_leaves:], num_leaves * 4),
    )


def uint_root(value: Unsigned | int, size: int) -> Hash40:
    """
    Compute the root of an unsigned integer `size` bytes wide.
    """
    return to_chunk(int(value).to_bytes(size, "little"))


def list_root(roots: Sequence[Hash40], limit: int) -> Hash40:
    """
    Compute the root of a list of at most `limit` elements, a power of two,
    from the roots of its elements.
    """
    return hash_nodes(merkleize(roots, limit), uint_root(len(roots), 32))


def progressive_list_root(roots: Sequence[Hash40]) -> Hash40:
    """
    Compute the root of a progressive list ([EIP-7916]) from the roots of its
    elements.

    [EIP-7916]: https://eips.ethereum.org/EIPS/eip-7916
    """
    return hash_nodes(merkleize_progressive(roots), uint_root(len(roots), 32))


def progressive_byte_list_root(data: Bytes) -> Hash40:
    """
    Compute the root of a progressive list of bytes ([EIP-7916]), which fill
    whole chunks.

    [EIP-7916]: https://eips.ethereum.org/EIPS/eip-7916
    """
    chunks = [
        to_chunk(data[i : i + BYTES_PER_CHUNK])
        for i in range(0, len(data), BYTES_PER_CHUNK)
    ]
    return hash_nodes(merkleize_progressive(chunks), uint_root(len(data), 32))


def container_root(field_roots: Sequence[Hash40]) -> Hash40:
    """
    Compute the root of a container from the roots of its fields, in order.
    """
    limit = 1
    while limit < len(field_roots):
        limit *= 2
    return merkleize(field_roots, limit)


def progressive_container_root(field_roots: Sequence[Hash40]) -> Hash40:
    """
    Compute the root of a progressive container ([EIP-7495]) from the roots
    of its fields, in order, all of them active.

    [EIP-7495]: https://eips.ethereum.org/EIPS/eip-7495
    """
    active_fields = (1 << len(field_roots)) - 1
    return hash_nodes(
        merkleize_progressive(field_roots),
        uint_root(active_fields, BYTES_PER_CHUNK),
    )


def compatible_union_root(selector: int, root: Hash40) -> Hash40:
    """
    Compute the root of a compatible union ([EIP-8016]) from the `selector`
    of the option it holds and that option's `root`.

    [EIP-8016]: https://eips.ethereum.org/EIPS/eip-8016
    """
    return hash_nodes(root, uint_root(selector, 1))


def signing_hash(root: Hash40, domain_type: Bytes4) -> Hash40:
    """
    Compute the hash that a signature over the object with the given `root`
    signs, as specified in [EIP-6493].

    The `domain_type` keeps signatures over different types of objects apart.

    [EIP-6493]: https://eips.ethereum.org/EIPS/eip-6493
    """
    domain = to_chunk(domain_type)
    return Hash40(shake256(SIGNING_PREFIX + root + domain, Hash40.LENGTH))
