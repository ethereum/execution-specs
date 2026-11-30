"""
leanSPHINCS signature verification.

.. contents:: Table of Contents
    :backlinks: none
    :local:

Introduction
------------

leanSPHINCS is a stateless hash-based signature scheme over Keccak-256: SLH-DSA
(FIPS 205) with WOTS+C as its one-time signature and a hypertree of three
layers of heights 8, 8 and 10. A message digest selects a FORS instance and
one leaf in each of its 24 trees. The FORS signature signs the message, and
the hypertree signs the FORS public key up to the root of the public key.

The hashes follow FIPS 205's SHAKE instances, with Keccak-256 standing in
for SHAKE256 and its output truncated to `N = 16` bytes. A public key is
`PK.seed || PK.root`, 32 bytes, and a signature is 7740 bytes.

The parameters and encodings are those of the `lean_sphincs` Rust library of
leanEthereum/leanVM at commit `f7ba4999ae523b94c8d0969b32762c3effea4cbd`.
"""

from typing import Final, List, Optional, Sequence, Tuple

from .hash import keccak256

N: Final[int] = 16
"""
The security parameter: the length of every hash value and of `PK.seed`.
"""

PUBLIC_KEY_LENGTH: Final[int] = 2 * N
"""
Length of a public key: `PK.seed || PK.root`.
"""

MESSAGE_LENGTH: Final[int] = 32
"""
Length of a signed message.
"""

COUNTER_LENGTH: Final[int] = 4
"""
Width of a WOTS+C encoding counter.
"""

CHAIN_LENGTH: Final[int] = 4
"""
One more than the number of steps of a hash chain (`2^w`, `w = 2`).
"""

CHUNK_BITS: Final[int] = 2
"""
Bits per WOTS+C chunk (`w`).
"""

CHAINS: Final[int] = 64
"""
Number of WOTS+C hash chains (`v`).
"""

TARGET_SUM: Final[int] = 128
"""
The sum every WOTS+C codeword must have.
"""

LAYER_HEIGHTS: Final[Tuple[int, ...]] = (8, 8, 10)
"""
Height of each hypertree layer's trees, bottom first.
"""

FORS_TREES: Final[int] = 24
"""
Number of trees of a FORS instance (`k`).
"""

FORS_HEIGHT: Final[int] = 10
"""
Height of a FORS tree (`a`).
"""

HYPERTREE_HEIGHT: Final[int] = sum(LAYER_HEIGHTS)
"""
Bits of an index naming a bottom leaf and its FORS instance (`h`).
"""

FORS_MESSAGE_BYTES: Final[int] = (FORS_TREES * FORS_HEIGHT + 7) // 8
TREE_INDEX_BYTES: Final[int] = (HYPERTREE_HEIGHT - LAYER_HEIGHTS[0] + 7) // 8
LEAF_INDEX_BYTES: Final[int] = (LAYER_HEIGHTS[0] + 7) // 8
DIGEST_CALLS: Final[int] = 2

SIGNATURE_LENGTH: Final[int] = (
    N
    + FORS_TREES * (N + FORS_HEIGHT * N)
    + sum(COUNTER_LENGTH + CHAINS * N + h * N for h in LAYER_HEIGHTS)
)
"""
Length of a signature: the randomizer, the FORS openings, then each
layer's counter, chain values and authentication path.
"""

# Address types of FIPS 205 §4.2, and WOTS+C's encoding.
WOTS_HASH: Final[int] = 0
WOTS_PK: Final[int] = 1
TREE: Final[int] = 2
FORS_TREE: Final[int] = 3
FORS_ROOTS: Final[int] = 4
WOTS_ENCODING: Final[int] = 7


def _address(
    layer: int,
    tree: int,
    address_type: int,
    key_pair: int = 0,
    word_2: int = 0,
    word_3: int = 0,
) -> bytes:
    """
    Return the 32-byte FIPS 205 address: the layer, the tree, the type,
    then the key pair address, the chain address or tree height, and the
    hash address or tree index.
    """
    return (
        layer.to_bytes(4, "big")
        + tree.to_bytes(12, "big")
        + address_type.to_bytes(4, "big")
        + key_pair.to_bytes(4, "big")
        + word_2.to_bytes(4, "big")
        + word_3.to_bytes(4, "big")
    )


def _tweaked_hash(pk_seed: bytes, address: bytes, message: bytes) -> bytes:
    """
    Compute `F`, `H` and `T_l`: `Trunc_N(Keccak256(PK.seed || ADRS || M))`.
    """
    return keccak256(pk_seed + address + message)[:N]


def _key_location(layer: int, index: int) -> Tuple[int, int]:
    """
    Return the tree and leaf of hypertree layer `layer` on the path of
    bottom index `index`.
    """
    height = LAYER_HEIGHTS[layer]
    position = index >> sum(LAYER_HEIGHTS[:layer])
    return position >> height, position & ((1 << height) - 1)


def _fold_path(
    leaf: bytes,
    leaf_index: int,
    path: Sequence[bytes],
    hash_node: "_NodeHasher",
) -> bytes:
    """
    Return the root that `leaf`, at `leaf_index`, and its authentication
    `path` reach.
    """
    current = leaf
    for height, sibling in enumerate(path):
        if (leaf_index >> height) & 1 == 0:
            children = current + sibling
        else:
            children = sibling + current
        current = hash_node(height + 1, leaf_index >> (height + 1), children)
    return current


class _NodeHasher:
    """Callable hashing node `j` at height `z` of a tree from its children."""

    def __call__(self, height: int, index: int, children: bytes) -> bytes:
        """Hash the node."""
        raise NotImplementedError


class _ForsNodeHasher(_NodeHasher):
    """Hash the nodes of one tree of a FORS instance."""

    def __init__(self, pk_seed: bytes, tree: int, leaf: int, c: int) -> None:
        self.pk_seed = pk_seed
        self.tree = tree
        self.leaf = leaf
        self.c = c

    def __call__(self, height: int, index: int, children: bytes) -> bytes:
        """Hash the node."""
        address = _address(
            0,
            self.tree,
            FORS_TREE,
            self.leaf,
            height,
            (self.c << (FORS_HEIGHT - height)) + index,
        )
        return _tweaked_hash(self.pk_seed, address, children)


class _HypertreeNodeHasher(_NodeHasher):
    """Hash the nodes of one tree of a hypertree layer."""

    def __init__(self, pk_seed: bytes, layer: int, tree: int) -> None:
        self.pk_seed = pk_seed
        self.layer = layer
        self.tree = tree

    def __call__(self, height: int, index: int, children: bytes) -> bytes:
        """Hash the node."""
        address = _address(self.layer, self.tree, TREE, 0, height, index)
        return _tweaked_hash(self.pk_seed, address, children)


def _message_digest(
    randomizer: bytes, pk_seed: bytes, pk_root: bytes, message: bytes
) -> Tuple[int, List[int]]:
    """
    Compute `H_msg` and split it into the bottom index of the hypertree and
    the leaf opened in each FORS tree.
    """
    seed = randomizer + pk_seed + pk_root + message
    digest = b"".join(
        keccak256(seed + i.to_bytes(4, "big")) for i in range(DIGEST_CALLS)
    )
    bits = int.from_bytes(digest, "big")
    total_bits = 8 * len(digest)

    def bit(position: int) -> int:
        return (bits >> (total_bits - 1 - position)) & 1

    leaves = []
    for c in range(FORS_TREES):
        value = 0
        for j in range(FORS_HEIGHT):
            value = (value << 1) | bit(FORS_HEIGHT * c + j)
        leaves.append(value)

    tree_start = FORS_MESSAGE_BYTES
    leaf_start = tree_start + TREE_INDEX_BYTES
    tree_bits = HYPERTREE_HEIGHT - LAYER_HEIGHTS[0]
    tree = int.from_bytes(digest[tree_start:leaf_start], "big") & (
        (1 << tree_bits) - 1
    )
    leaf = int.from_bytes(
        digest[leaf_start : leaf_start + LEAF_INDEX_BYTES], "big"
    ) & ((1 << LAYER_HEIGHTS[0]) - 1)
    return (tree << LAYER_HEIGHTS[0]) | leaf, leaves


def _codeword(
    pk_seed: bytes,
    layer: int,
    tree: int,
    leaf: int,
    message: bytes,
    counter: bytes,
) -> Optional[List[int]]:
    """
    Encode `message` under `counter` as a WOTS+C codeword, or return
    `None` when the chunks do not sum to `TARGET_SUM`.
    """
    address = _address(layer, tree, WOTS_ENCODING, leaf)
    value = int.from_bytes(
        _tweaked_hash(pk_seed, address, message + counter), "big"
    )
    chunks = [
        (value >> (CHUNK_BITS * (CHAINS - 1 - i))) & (CHAIN_LENGTH - 1)
        for i in range(CHAINS)
    ]
    if sum(chunks) != TARGET_SUM:
        return None
    return chunks


def verify(public_key: bytes, message: bytes, signature: bytes) -> bool:
    """
    Check whether `signature` is a valid leanSPHINCS signature of the
    32-byte `message` under `public_key`.

    Every input of the right lengths is decoded: there is no encoding a
    verifier could reject before hashing.
    """
    if (
        len(public_key) != PUBLIC_KEY_LENGTH
        or len(message) != MESSAGE_LENGTH
        or len(signature) != SIGNATURE_LENGTH
    ):
        return False

    pk_seed, pk_root = public_key[:N], public_key[N:]

    position = 0

    def take(length: int) -> bytes:
        nonlocal position
        position += length
        return signature[position - length : position]

    randomizer = take(N)
    index, fors_leaves = _message_digest(randomizer, pk_seed, pk_root, message)

    # Recover the FORS public key from the opening of each tree.
    fors_tree, fors_leaf = _key_location(0, index)
    roots = b""
    for c in range(FORS_TREES):
        secret = take(N)
        path = [take(N) for _ in range(FORS_HEIGHT)]
        leaf_address = _address(
            0,
            fors_tree,
            FORS_TREE,
            fors_leaf,
            0,
            (c << FORS_HEIGHT) + fors_leaves[c],
        )
        leaf = _tweaked_hash(pk_seed, leaf_address, secret)
        roots += _fold_path(
            leaf,
            fors_leaves[c],
            path,
            _ForsNodeHasher(pk_seed, fors_tree, fors_leaf, c),
        )
    signed = _tweaked_hash(
        pk_seed,
        _address(0, fors_tree, FORS_ROOTS, fors_leaf),
        roots,
    )

    # Climb the hypertree, each layer's one-time key signing the root of
    # the layer below.
    for layer, height in enumerate(LAYER_HEIGHTS):
        tree, leaf_index = _key_location(layer, index)
        counter = take(COUNTER_LENGTH)
        chains = [take(N) for _ in range(CHAINS)]
        path = [take(N) for _ in range(height)]

        chunks = _codeword(pk_seed, layer, tree, leaf_index, signed, counter)
        if chunks is None:
            return False

        ends = b""
        for i, value in enumerate(chunks):
            current = chains[i]
            for step in range(value, CHAIN_LENGTH - 1):
                address = _address(layer, tree, WOTS_HASH, leaf_index, i, step)
                current = _tweaked_hash(pk_seed, address, current)
            ends += current

        one_time_key = _tweaked_hash(
            pk_seed, _address(layer, tree, WOTS_PK, leaf_index), ends
        )
        signed = _fold_path(
            one_time_key,
            leaf_index,
            path,
            _HypertreeNodeHasher(pk_seed, layer, tree),
        )

    assert position == SIGNATURE_LENGTH
    return signed == pk_root
