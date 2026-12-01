"""
leanSPHINCS signature verification.

.. contents:: Table of Contents
    :backlinks: none
    :local:

Introduction
------------

leanSPHINCS is a stateless hash-based signature scheme over Keccak-256:
SLH-DSA (FIPS 205) with WOTS+C as its one-time signature, under a
hypertree of three layers of heights 8, 8 and 10. A message digest picks a
FORS instance under one bottom leaf, and one leaf in each of its 24 trees.
The FORS openings lead to the instance's public key, which the bottom
one-time key signs, and each layer signs the root of the layer below, up to
`PK.root`.

This module is a port of the `Cryptography/Sphincs` module of
ethereum/EthLib at commit `f0e41b61ed6349f7ae35e8a4528c7da847bf27a8`, which
specifies the scheme and both of its encodings. Each section below follows
one of its Lean modules, with the same names in snake case, restricted to
what verification needs: `Constants`, `Types`, `Address`, `TweakableHash`,
`Encoding`, `Ots`, `Tree`, `Fors`, `Digest`, `Verify` and
`Serialization`.
"""

from dataclasses import dataclass
from enum import IntEnum
from typing import Final, List, Optional, Sequence, Tuple, final

from .hash import keccak256

# --- Constants ---------------------------------------------------------------

N: Final[int] = 16
"""
`n`: the length in bytes of a hash value, of `PK.seed` and of a Merkle
node.
"""

MESSAGE_LEN: Final[int] = 32
"""The message length in bytes: a 256-bit message hash."""

RANDOMIZER_LEN: Final[int] = N
"""The length in bytes of the randomizer `R`."""

COUNTER_LEN: Final[int] = 4
"""The length in bytes of a WOTS+C counter, a big-endian 32-bit word."""

HASH_LEN: Final[int] = 32
"""The length in bytes of one output of Keccak-256."""

CHAIN_LENGTH: Final[int] = 4
"""The positions of one hash chain, `2^w` for `w = 2`."""

V: Final[int] = 64
"""`v`: the chains of one one-time key, `8n / w`."""

TARGET_SUM: Final[int] = 128
"""`T`: the sum of the digits of a codeword, replacing the checksum."""

TOP_HEIGHT: Final[int] = 10
"""`h_2`: the height of the top layer's one tree."""

LOWER_HEIGHT: Final[int] = 8
"""`h_0 = h_1`: the height of each tree on the two layers below the top."""

HEIGHT: Final[int] = TOP_HEIGHT + 2 * LOWER_HEIGHT
"""`h`: the bits of an index, which names a bottom leaf and its FORS."""

FORS_TREES: Final[int] = 24
"""`k`: the trees of one FORS instance."""

FORS_HEIGHT: Final[int] = 10
"""`a`: the height of each FORS tree."""

MD_BYTES: Final[int] = (FORS_TREES * FORS_HEIGHT + 7) // 8
"""The bytes of `md`, the FORS leaves: `ceil(k a / 8) = 30`."""

TREE_INDEX_BYTES: Final[int] = (HEIGHT - LOWER_HEIGHT + 7) // 8
"""The bytes of the tree index: `ceil((h - h_0) / 8) = 3`."""

LEAF_INDEX_BYTES: Final[int] = (LOWER_HEIGHT + 7) // 8
"""The bytes of the bottom leaf index: `ceil(h_0 / 8) = 1`."""

DIGEST_BYTES: Final[int] = MD_BYTES + TREE_INDEX_BYTES + LEAF_INDEX_BYTES
"""`m`: the bytes of `H_msg`, the three fields together."""

DIGEST_CALLS: Final[int] = (DIGEST_BYTES + HASH_LEN - 1) // HASH_LEN
"""The Keccak-256 calls of `H_msg`, `ceil(m / 32)`."""

PUB_KEY_SIZE: Final[int] = 2 * N
"""Bytes in a serialized public key: `PK.seed`, then `PK.root`."""

TREE_OPENING_SIZE: Final[int] = N + FORS_HEIGHT * N
"""Bytes in one FORS tree's opening: the secret, then `a` path nodes."""


def layer_sig_size(height: int) -> int:
    """
    Return the bytes in one layer's signature of height `height`: counter,
    chain values, path.
    """
    return COUNTER_LEN + V * N + height * N


SIG_SIZE: Final[int] = (
    RANDOMIZER_LEN
    + FORS_TREES * TREE_OPENING_SIZE
    + 2 * layer_sig_size(LOWER_HEIGHT)
    + layer_sig_size(TOP_HEIGHT)
)
"""
Bytes in a serialized signature: the randomizer, the FORS openings, then
the three layers from the bottom up, 7740 in all.
"""

# --- Types -------------------------------------------------------------------


def to_int(x: bytes) -> int:
    """`toInt(X, k)` (FIPS 205 Algorithm 2): read `x` big-endian."""
    return int.from_bytes(x, "big")


def to_byte(k: int, x: int) -> bytes:
    """
    `toByte(x, k)` (FIPS 205 Algorithm 3): the `k` low bytes of `x`, most
    significant first.
    """
    return (x % 256**k).to_bytes(k, "big")


class Layer(IntEnum):
    """
    One of the three layers of the hypertree, counted from the bottom as
    the layer word of an address counts them.
    """

    BOTTOM = 0
    """Layer 0: its one-time keys sign FORS public keys."""

    MIDDLE = 1
    """Layer 1: its one-time keys sign the roots of bottom trees."""

    TOP = 2
    """Layer 2: one tree, whose root is `PK.root`."""

    @property
    def height(self) -> int:
        """`h_l`: the height of each tree of the layer."""
        return TOP_HEIGHT if self is Layer.TOP else LOWER_HEIGHT

    @property
    def below(self) -> int:
        """`beta_l`: the index bits below the layer."""
        return LOWER_HEIGHT * int(self)


@final
@dataclass(frozen=True)
class OtsKey:
    """
    A one-time key `K = (l, tau, e)`: its layer, its tree on that layer and
    its leaf in that tree, which is FIPS 205's key pair address.
    """

    layer: Layer
    tree: int
    leaf: int

    @classmethod
    def of_index(cls, layer: Layer, idx: int) -> "OtsKey":
        """
        `K_l(idx)`: the key of `layer` on the way from index `idx` up to
        the root (FIPS 205 §7).
        """
        return cls(
            layer=layer,
            tree=idx >> (layer.below + layer.height),
            leaf=(idx >> layer.below) % 2**layer.height,
        )


def split_digests(data: bytes) -> Tuple[bytes, ...]:
    """Cut a byte field into consecutive `n`-byte digests."""
    return tuple(data[i : i + N] for i in range(0, len(data), N))


# --- Address -----------------------------------------------------------------


class AdrsType(IntEnum):
    """
    What one hash call computes: the address types of FIPS 205 §4.2, and
    7 for the WOTS+C encoding, which FIPS 205 does not have.
    """

    WOTS_HASH = 0
    WOTS_PK = 1
    TREE = 2
    FORS_TREE = 3
    FORS_ROOTS = 4
    WOTS_PRF = 5
    FORS_PRF = 6
    WOTS_ENC = 7


def encode_adrs(
    layer: int,
    tree: int,
    adrs_type: int,
    key_pair: int,
    word2: int,
    word3: int,
) -> bytes:
    """
    `enc(l, tau, t, u_1, u_2, u_3)`: the 32 bytes of one address, in words
    of 4, 12, 4, 4, 4 and 4 bytes, each big-endian (FIPS 205 §4.2). The
    tree is held modulo `2^64`, and every other word modulo `2^32`.
    """
    return (
        to_byte(4, layer)
        + to_byte(12, tree % 2**64)
        + to_byte(4, adrs_type)
        + to_byte(4, key_pair)
        + to_byte(4, word2)
        + to_byte(4, word3)
    )


def adrs(
    adrs_type: AdrsType,
    layer: Layer,
    tree: int,
    key_pair: int,
    word2: int,
    word3: int,
) -> bytes:
    """`ADRS` of a type in tree `tree` of a layer, with its last words."""
    return encode_adrs(
        int(layer), tree, int(adrs_type), key_pair, word2, word3
    )


def key_adrs(
    adrs_type: AdrsType, key: OtsKey, word2: int, word3: int
) -> bytes:
    """An address of a one-time key: its tree's, its leaf the key pair."""
    return adrs(adrs_type, key.layer, key.tree, key.leaf, word2, word3)


def adrs_chain(key: OtsKey, i: int, mu: int) -> bytes:
    """`ADRS_chain(K, i, mu)`: the step of chain `i` from position `mu`."""
    return key_adrs(AdrsType.WOTS_HASH, key, i, mu)


def adrs_pk(key: OtsKey) -> bytes:
    """`ADRS_pk(K)`: the Merkle leaf of a one-time key."""
    return key_adrs(AdrsType.WOTS_PK, key, 0, 0)


def adrs_node(layer: Layer, tree: int, z: int, j: int) -> bytes:
    """`ADRS_node(l, tau, z, j)`: node `j` at height `z` of a tree."""
    return adrs(AdrsType.TREE, layer, tree, 0, z, j)


def adrs_enc(key: OtsKey) -> bytes:
    """`ADRS_enc(K)`: the digest a one-time key signs."""
    return key_adrs(AdrsType.WOTS_ENC, key, 0, 0)


def adrs_fors(idx: int, z: int, j: int) -> bytes:
    """
    `ADRS_fors(idx, z, j)`: a FORS leaf (`z = 0`) or node of instance
    `idx`, which sits at the bottom key `K_0(idx)`.
    """
    return key_adrs(
        AdrsType.FORS_TREE, OtsKey.of_index(Layer.BOTTOM, idx), z, j
    )


def adrs_roots(idx: int) -> bytes:
    """`ADRS_roots(idx)`: the FORS public key of instance `idx`."""
    return key_adrs(
        AdrsType.FORS_ROOTS, OtsKey.of_index(Layer.BOTTOM, idx), 0, 0
    )


# --- TweakableHash -----------------------------------------------------------


def th(pk_seed: bytes, address: bytes, payload: bytes) -> bytes:
    """
    `Th(PK.seed, ADRS, M) = Trunc_n(Keccak256(PK.seed | ADRS | M))`: FIPS
    205's `F`, `H` and `T_l`, with Keccak-256 in place of SHAKE256.
    """
    return bytes(keccak256(pk_seed + address + payload)[:N])


# --- Encoding ----------------------------------------------------------------


def digits(d: bytes) -> Tuple[int, ...]:
    """
    The 64 digits of a digest, `base_2b(D, w, v)` (FIPS 205 Algorithm 4):
    digit `i` is two bits of byte `floor(i / 4)`, the top two first.
    """
    return tuple((d[i // 4] >> (6 - 2 * (i % 4))) % 4 for i in range(V))


def codeword(d: bytes) -> Optional[Tuple[int, ...]]:
    """
    The codeword a digest is, one position per chain, or `None` when its
    digits do not sum to `TARGET_SUM`.
    """
    x = digits(d)
    return x if sum(x) == TARGET_SUM else None


# --- Ots ---------------------------------------------------------------------


def chain(
    pk_seed: bytes,
    key: OtsKey,
    i: int,
    start: int,
    steps: int,
    value: bytes,
) -> bytes:
    """
    Walk chain `i` for `steps` steps from position `start`, FIPS 205's
    `chain`: each step is `F` under `ADRS_chain(K, i, mu)`, with `mu` the
    position it leaves.
    """
    assert start + steps < CHAIN_LENGTH
    for mu in range(start, start + steps):
        value = th(pk_seed, adrs_chain(key, i, mu), value)
    return value


def ots_leaf_hash(pk_seed: bytes, key: OtsKey, ends: Sequence[bytes]) -> bytes:
    """`T_v` over the ends of the 64 chains: the leaf of a one-time key."""
    return th(pk_seed, adrs_pk(key), b"".join(ends))


def encode(
    pk_seed: bytes, key: OtsKey, msg: bytes, counter: int
) -> Optional[Tuple[int, ...]]:
    """
    `Enc(K, M, c)`: the codeword `Th(PK.seed, ADRS_enc(K), M | BE_32(c))`,
    or `None` when it is not one.
    """
    return codeword(
        th(pk_seed, adrs_enc(key), msg + to_byte(COUNTER_LEN, counter))
    )


def ots_leaf(
    pk_seed: bytes,
    key: OtsKey,
    msg: bytes,
    counter: int,
    y: Sequence[bytes],
) -> Optional[bytes]:
    """
    `Wots.leaf(K, M, c, y)`: the leaf a claimed one-time signature leads
    to, FIPS 205's `wots_pkFromSig`, or `None` when the counter does not
    encode the message as a codeword.
    """
    x = encode(pk_seed, key, msg, counter)
    if x is None:
        return None
    ends = [
        chain(pk_seed, key, i, x[i], CHAIN_LENGTH - 1 - x[i], y[i])
        for i in range(V)
    ]
    return ots_leaf_hash(pk_seed, key, ends)


# --- Tree --------------------------------------------------------------------


class NodeHash:
    """
    The hash of the parent at height `z` and index `j` of one Merkle tree,
    from its left and right children.
    """

    def __call__(self, z: int, j: int, left: bytes, right: bytes) -> bytes:
        """Hash the parent."""
        raise NotImplementedError


class TreeNodeHash(NodeHash):
    """
    `X_{z,j} = H(PK.seed, ADRS_node(l, tau, z, j), left | right)`: the
    nodes of tree `tau` of layer `l` (FIPS 205 Algorithm 9).
    """

    def __init__(self, pk_seed: bytes, layer: Layer, tree: int) -> None:
        self.pk_seed = pk_seed
        self.layer = layer
        self.tree = tree

    def __call__(self, z: int, j: int, left: bytes, right: bytes) -> bytes:
        """Hash the parent."""
        return th(
            self.pk_seed, adrs_node(self.layer, self.tree, z, j), left + right
        )


def climb(
    node_hash: NodeHash, j: int, current: bytes, siblings: Sequence[bytes]
) -> bytes:
    """
    The node reached by climbing from node `j` at height 0, one sibling per
    height: the node held is the left child when its index is even.
    """
    for z, sibling in enumerate(siblings):
        if j % 2 == 0:
            left, right = current, sibling
        else:
            left, right = sibling, current
        j //= 2
        current = node_hash(z + 1, j, left, right)
    return current


def fold(
    pk_seed: bytes,
    layer: Layer,
    tree: int,
    e: int,
    leaf: bytes,
    pi: Sequence[bytes],
) -> bytes:
    """
    `Tree.fold`: the root path `pi` leads to from the leaf of key `e` of
    tree `tree`, the climb of FIPS 205's `xmss_pkFromSig`.
    """
    return climb(TreeNodeHash(pk_seed, layer, tree), e, leaf, pi)


# --- Fors --------------------------------------------------------------------


@final
@dataclass(frozen=True)
class TreeOpening:
    """The opening of one FORS tree at one leaf."""

    secret: bytes
    """The secret of the leaf the message digest picked."""

    path: Tuple[bytes, ...]
    """The leaf's 10 path nodes, from height 0 up."""


def fors_tree_index(kappa: int, z: int, j: int) -> int:
    """
    The tree index of node `j` at height `z` of tree `kappa`,
    `kappa 2^(a - z) + j`, counting the nodes at height `z` across trees.
    """
    return kappa * 2 ** (FORS_HEIGHT - z) + j


def fors_leaf_hash(
    pk_seed: bytes, idx: int, kappa: int, s: int, secret: bytes
) -> bytes:
    """`Y_{0,s}`: leaf `s` of tree `kappa` of instance `idx`."""
    return th(pk_seed, adrs_fors(idx, 0, fors_tree_index(kappa, 0, s)), secret)


class ForsNodeHash(NodeHash):
    """
    `Y_{z,j} = H(PK.seed, ADRS_fors(idx, z, kappa 2^(a-z) + j), left |
    right)`: the nodes of tree `kappa` of instance `idx` (FIPS 205
    Algorithm 15).
    """

    def __init__(self, pk_seed: bytes, idx: int, kappa: int) -> None:
        self.pk_seed = pk_seed
        self.idx = idx
        self.kappa = kappa

    def __call__(self, z: int, j: int, left: bytes, right: bytes) -> bytes:
        """Hash the parent."""
        address = adrs_fors(self.idx, z, fors_tree_index(self.kappa, z, j))
        return th(self.pk_seed, address, left + right)


def fors_pk_from_roots(
    pk_seed: bytes, idx: int, roots: Sequence[bytes]
) -> bytes:
    """
    `T_k` over the roots of the 24 trees, tree 0 first: the FORS public key
    of instance `idx`.
    """
    return th(pk_seed, adrs_roots(idx), b"".join(roots))


def tree_recover(
    pk_seed: bytes, idx: int, kappa: int, s: int, opening: TreeOpening
) -> bytes:
    """The root of tree `kappa` that an opening at leaf `s` leads to."""
    leaf = fors_leaf_hash(pk_seed, idx, kappa, s, opening.secret)
    return climb(ForsNodeHash(pk_seed, idx, kappa), s, leaf, opening.path)


def fors_recover(
    pk_seed: bytes,
    idx: int,
    leaves: Sequence[int],
    openings: Sequence[TreeOpening],
) -> bytes:
    """
    `Fors.recover(idx, s, openings)`: the FORS public key the openings lead
    to, FIPS 205's `fors_pkFromSig`.
    """
    roots = [
        tree_recover(pk_seed, idx, kappa, leaves[kappa], openings[kappa])
        for kappa in range(FORS_TREES)
    ]
    return fors_pk_from_roots(pk_seed, idx, roots)


# --- Digest ------------------------------------------------------------------


def h_msg(rho: bytes, pk_seed: bytes, pk_root: bytes, msg: bytes) -> bytes:
    """
    `H_msg(R, PK.seed, PK.root, M)`: the first 34 bytes of MGF1 (RFC 8017)
    on Keccak-256 over `Z = R | PK.seed | PK.root | M`. Unlike FIPS 205
    §11.2, `Z` is not hashed first and the message is not framed.
    """
    z = rho + pk_seed + pk_root + msg
    calls = b"".join(keccak256(z + to_byte(4, i)) for i in range(DIGEST_CALLS))
    return calls[:DIGEST_BYTES]


def msb_field(x: bytes, offset: int, width: int) -> int:
    """
    The `width` bits of `x` from bit `offset`, most significant first: one
    integer of `base_2b`.
    """
    value = 0
    for p in range(offset, offset + width):
        value = 2 * value + ((x[p // 8] >> (7 - p % 8)) % 2)
    return value


def digest_leaves(d: bytes) -> List[int]:
    """
    `(s_0, ..., s_23) = base_2b(md, a, k)`: the leaf of each FORS tree,
    from the first 30 bytes of the digest (FIPS 205 Algorithm 19, line 6).
    """
    return [
        msb_field(d, FORS_HEIGHT * kappa, FORS_HEIGHT)
        for kappa in range(FORS_TREES)
    ]


def digest_tree(d: bytes) -> int:
    """
    The tree index: bytes 30 to 32 of the digest, big-endian, cut to
    `h - h_0 = 18` bits (FIPS 205 Algorithm 19, lines 7 and 9).
    """
    field = d[MD_BYTES : MD_BYTES + TREE_INDEX_BYTES]
    return to_int(field) % 2 ** (HEIGHT - LOWER_HEIGHT)


def digest_leaf(d: bytes) -> int:
    """
    The bottom leaf index: byte 33 of the digest, cut to `h_0 = 8` bits
    (FIPS 205 Algorithm 19, lines 8 and 10).
    """
    start = MD_BYTES + TREE_INDEX_BYTES
    return to_int(d[start : start + LEAF_INDEX_BYTES]) % 2**LOWER_HEIGHT


def digest_index(d: bytes) -> int:
    """`idx = tree * 2^h_0 + leaf`: the bottom leaf the digest names."""
    return digest_tree(d) * 2**LOWER_HEIGHT + digest_leaf(d)


# --- Verify ------------------------------------------------------------------


@final
@dataclass(frozen=True)
class PublicKey:
    """What a verifier knows about a signer: `PK = (PK.seed, PK.root)`."""

    pk_seed: bytes
    root: bytes


@final
@dataclass(frozen=True)
class LayerSignature:
    """One layer's signature: a one-time signature and its key's path."""

    counter: int
    """The counter under which the signed message encodes to a codeword."""

    chain_values: Tuple[bytes, ...]
    """One value per chain, revealed at the position its digit names."""

    path: Tuple[bytes, ...]
    """The key's path, from the leaf up."""


@final
@dataclass(frozen=True)
class Signature:
    """A signature: the randomizer, the FORS openings and each layer's."""

    randomizer: bytes
    fors: Tuple[TreeOpening, ...]
    bottom: LayerSignature
    middle: LayerSignature
    top: LayerSignature


def layer_root(
    pk_seed: bytes, layer: Layer, idx: int, msg: bytes, sig: LayerSignature
) -> Optional[bytes]:
    """
    The root one layer's signature of `msg` leads to, or `None` when the
    counter does not encode the message as a codeword.
    """
    key = OtsKey.of_index(layer, idx)
    leaf = ots_leaf(pk_seed, key, msg, sig.counter, sig.chain_values)
    if leaf is None:
        return None
    return fold(pk_seed, layer, key.tree, key.leaf, leaf, sig.path)


def verify(pk: PublicKey, m: bytes, sig: Signature) -> bool:
    """
    `Ver(PK, M, sigma)` (FIPS 205 Algorithm 20): whether `sig` signs the
    32-byte message `m` under `pk`.

    The digest names the index and the leaf of each FORS tree, the
    openings lead to a FORS public key, and each layer, from the bottom
    up, signs what the layer below leads to. A layer that fails ends
    verification.
    """
    d = h_msg(sig.randomizer, pk.pk_seed, pk.root, m)
    idx = digest_index(d)
    signed = fors_recover(pk.pk_seed, idx, digest_leaves(d), sig.fors)
    for layer, layer_sig in (
        (Layer.BOTTOM, sig.bottom),
        (Layer.MIDDLE, sig.middle),
        (Layer.TOP, sig.top),
    ):
        root = layer_root(pk.pk_seed, layer, idx, signed, layer_sig)
        if root is None:
            return False
        signed = root
    return signed == pk.root


# --- Serialization -----------------------------------------------------------


def decode_public_key(data: bytes) -> PublicKey:
    """
    Decode a public key from 32 bytes, `PK.seed | PK.root`. Length is the
    only check: every 32-byte string is a public key.
    """
    if len(data) != PUB_KEY_SIZE:
        raise ValueError(f"bad public key size: {len(data)}")
    return PublicKey(pk_seed=bytes(data[:N]), root=bytes(data[N:]))


def decode_signature(data: bytes) -> Signature:
    """
    Decode a signature from 7740 bytes (FIPS 205 §9.2): the randomizer,
    each FORS tree's secret and path, then each layer's counter, chain
    values and path, from the bottom up. Length is the only check: every
    7740-byte string decodes, and decoding does not verify it.
    """
    if len(data) != SIG_SIZE:
        raise ValueError(f"bad signature size: {len(data)}")
    data = bytes(data)
    position = 0

    def take(length: int) -> bytes:
        nonlocal position
        position += length
        return data[position - length : position]

    randomizer = take(RANDOMIZER_LEN)
    fors = tuple(
        TreeOpening(secret=take(N), path=split_digests(take(FORS_HEIGHT * N)))
        for _ in range(FORS_TREES)
    )
    bottom, middle, top = (
        LayerSignature(
            counter=to_int(take(COUNTER_LEN)),
            chain_values=split_digests(take(V * N)),
            path=split_digests(take(layer.height * N)),
        )
        for layer in Layer
    )
    return Signature(randomizer, fors, bottom, middle, top)
