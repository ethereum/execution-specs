"""
Deterministic leanSPHINCS key generation and signing for tests.

A port of the `KeyGen` and `Sign` modules of the `Cryptography/Sphincs`
module of ethereum/EthLib at commit
`f0e41b61ed6349f7ae35e8a4528c7da847bf27a8`, with the parts of `Ots`,
`Tree`, `Fors` and `Digest` that only the signer needs. Verification, and
everything it shares with signing, is `ethereum.crypto.lean_sphincs`.
"""

from dataclasses import dataclass
from functools import lru_cache
from typing import Callable, List, Optional, Tuple

from ethereum.crypto.hash import keccak256
from ethereum.crypto.lean_sphincs import (
    CHAIN_LENGTH,
    COUNTER_LEN,
    FORS_HEIGHT,
    FORS_TREES,
    MESSAGE_LEN,
    AdrsType,
    ForsNodeHash,
    Layer,
    LayerSignature,
    N,
    NodeHash,
    OtsKey,
    PublicKey,
    Signature,
    TreeNodeHash,
    TreeOpening,
    V,
    chain,
    digest_index,
    digest_leaves,
    encode,
    fors_leaf_hash,
    fors_pk_from_roots,
    fors_tree_index,
    h_msg,
    key_adrs,
    ots_leaf_hash,
    th,
    to_byte,
)

SEED_LEN = 32
"""The length in bytes of `SK.seed`, the whole secret key."""

SEED_TAG = b"leanSPHINCS"
"""
The scheme's name, hashed before `SK.seed` in the key expansion, and the
context of `PRF_msg`.
"""

MAX_COUNTER_TRIALS = 2**32
"""`C_max`: the counters a one-time signature may try."""

Prf = Callable[[bytes], bytes]
"""A source of secret values, as a function of the address."""

# --- Address -----------------------------------------------------------------


def adrs_prf(key: OtsKey, i: int) -> bytes:
    """`ADRS_prf(K, i)`: the start of chain `i` of a one-time key."""
    return key_adrs(AdrsType.WOTS_PRF, key, i, 0)


def adrs_fprf(idx: int, j: int) -> bytes:
    """`ADRS_fprf(idx, j)`: the secret of the FORS leaf of tree index `j`."""
    return key_adrs(
        AdrsType.FORS_PRF, OtsKey.of_index(Layer.BOTTOM, idx), 0, j
    )


# --- TweakableHash -----------------------------------------------------------


def prf(pk_seed: bytes, sk_seed: bytes) -> Prf:
    """`PRF(PK.seed, SK.seed, ADRS) = Th(PK.seed, ADRS, SK.seed)`."""
    return lambda address: th(pk_seed, address, sk_seed)


# --- Merkle ------------------------------------------------------------------


@dataclass(frozen=True)
class Built:
    """Every node of a Merkle tree, `levels[z][j]` at height `z`."""

    levels: List[List[bytes]]

    @property
    def value(self) -> bytes:
        """The root."""
        return self.levels[-1][0]

    def path(self, j: int) -> Tuple[bytes, ...]:
        """The path of leaf `j`, from the leaf up."""
        return tuple(
            self.levels[z][(j >> z) ^ 1] for z in range(len(self.levels) - 1)
        )


def build(node_hash: NodeHash, leaves: List[bytes]) -> Built:
    """Every node above `leaves`, each computed once."""
    levels = [leaves]
    while len(levels[-1]) > 1:
        below = levels[-1]
        levels.append(
            [
                node_hash(len(levels), j, below[2 * j], below[2 * j + 1])
                for j in range(len(below) // 2)
            ]
        )
    return Built(levels)


# --- Ots ---------------------------------------------------------------------


def chain_starts(secrets: Prf, key: OtsKey) -> List[bytes]:
    """The starts of the 64 chains of one key, one `PRF` each."""
    return [secrets(adrs_prf(key, i)) for i in range(V)]


def ots_public_leaf(pk_seed: bytes, secrets: Prf, key: OtsKey) -> bytes:
    """The leaf of a key, from its secrets: FIPS 205's `wots_pkGen`."""
    starts = chain_starts(secrets, key)
    ends = [
        chain(pk_seed, key, i, 0, CHAIN_LENGTH - 1, starts[i])
        for i in range(V)
    ]
    return ots_leaf_hash(pk_seed, key, ends)


def ots_sign(
    pk_seed: bytes, secrets: Prf, key: OtsKey, msg: bytes
) -> Optional[Tuple[int, Tuple[bytes, ...]]]:
    """
    `Wots.sign(K, M)`: the least counter whose encoding of `msg` is a
    codeword `x`, and chain `i` revealed at position `x_i`.
    """
    for counter in range(MAX_COUNTER_TRIALS):
        x = encode(pk_seed, key, msg, counter)
        if x is not None:
            break
    else:
        return None
    starts = chain_starts(secrets, key)
    return counter, tuple(
        chain(pk_seed, key, i, 0, x[i], starts[i]) for i in range(V)
    )


# --- Tree --------------------------------------------------------------------


def build_tree(pk_seed: bytes, secrets: Prf, layer: Layer, tree: int) -> Built:
    """Every node of tree `tree` of a layer, each computed once."""
    leaves = [
        ots_public_leaf(pk_seed, secrets, OtsKey(layer, tree, e))
        for e in range(2**layer.height)
    ]
    return build(TreeNodeHash(pk_seed, layer, tree), leaves)


# --- Fors --------------------------------------------------------------------


def fors_secret(secrets: Prf, idx: int, kappa: int, s: int) -> bytes:
    """`sk_{kappa,s}`: the secret of leaf `s` of tree `kappa`."""
    return secrets(adrs_fprf(idx, fors_tree_index(kappa, 0, s)))


def tree_open(
    pk_seed: bytes, secrets: Prf, idx: int, kappa: int, s: int
) -> Tuple[TreeOpening, bytes]:
    """
    The opening of tree `kappa` of instance `idx` at leaf `s`, and the
    tree's root.
    """
    leaves = [
        fors_leaf_hash(
            pk_seed, idx, kappa, j, fors_secret(secrets, idx, kappa, j)
        )
        for j in range(2**FORS_HEIGHT)
    ]
    tree = build(ForsNodeHash(pk_seed, idx, kappa), leaves)
    opening = TreeOpening(
        secret=fors_secret(secrets, idx, kappa, s), path=tree.path(s)
    )
    return opening, tree.value


def fors_sign(
    pk_seed: bytes, secrets: Prf, idx: int, leaves: List[int]
) -> Tuple[Tuple[TreeOpening, ...], bytes]:
    """
    `Fors.sign(idx, s)`: the opening of every tree at the leaf the digest
    picked for it, and `Fors.key(idx)`.
    """
    opened = [
        tree_open(pk_seed, secrets, idx, kappa, leaves[kappa])
        for kappa in range(FORS_TREES)
    ]
    key = fors_pk_from_roots(pk_seed, idx, [root for _, root in opened])
    return tuple(opening for opening, _ in opened), key


# --- Digest ------------------------------------------------------------------


def framed_message(msg: bytes) -> bytes:
    """`M' = 0x00 | len(ctx) | ctx | M`, with the scheme's name as `ctx`."""
    return bytes([0, len(SEED_TAG)]) + SEED_TAG + msg


def prf_msg(sk_prf: bytes, opt_rand: bytes, msg: bytes) -> bytes:
    """
    `R = PRF_msg(SK.prf, opt_rand, M')`, the first `n` bytes of
    `H(SK.prf | opt_rand | M')`.
    """
    return bytes(keccak256(sk_prf + opt_rand + framed_message(msg))[:N])


# --- KeyGen ------------------------------------------------------------------


def expand_key(seed: bytes) -> Tuple[bytes, bytes]:
    """
    The key expansion of `SK.seed`: `PK.seed` from domain 0, the first `n`
    bytes of `H("leanSPHINCS" | SK.seed | 0x00)`, then all of `SK.prf`
    from domain 1.
    """
    pk_seed = bytes(keccak256(SEED_TAG + seed + b"\x00")[:N])
    sk_prf = bytes(keccak256(SEED_TAG + seed + b"\x01"))
    return pk_seed, sk_prf


@lru_cache(maxsize=None)
def _expanded(seed: bytes) -> Tuple[bytes, bytes, Built]:
    """The expanded key of `SK.seed` and its top tree, built once."""
    if len(seed) != SEED_LEN:
        raise ValueError(f"bad seed size: {len(seed)}")
    pk_seed, sk_prf = expand_key(seed)
    top = build_tree(pk_seed, prf(pk_seed, seed), Layer.TOP, 0)
    return pk_seed, sk_prf, top


def key_gen(seed: bytes) -> PublicKey:
    """
    `Gen`: the public key of `SK.seed`, `PK.seed` then the root of the top
    tree (FIPS 205 Algorithm 18). `SK.seed` alone is the secret key.
    """
    pk_seed, _, top = _expanded(bytes(seed))
    return PublicKey(pk_seed=pk_seed, root=top.value)


# --- Sign --------------------------------------------------------------------


def sign_layer(
    pk_seed: bytes,
    secrets: Prf,
    layer: Layer,
    idx: int,
    tree: Built,
    msg: bytes,
) -> LayerSignature:
    """One layer's signature of `msg`, and the path of its key."""
    key = OtsKey.of_index(layer, idx)
    signed = ots_sign(pk_seed, secrets, key, msg)
    if signed is None:
        raise ValueError(f"no codeword on layer {int(layer)}")
    counter, chain_values = signed
    return LayerSignature(
        counter=counter, chain_values=chain_values, path=tree.path(key.leaf)
    )


def sign(seed: bytes, msg: bytes) -> Signature:
    """
    `Sign(SK, M)`: sign the 32-byte `msg` with `SK.seed`, FIPS 205's
    `slh_sign_internal` with `opt_rand = PK.seed`, so one key and one
    message give one signature.

    Never sign more than `2^30` messages with one key.
    """
    seed, msg = bytes(seed), bytes(msg)
    if len(msg) != MESSAGE_LEN:
        raise ValueError(f"bad message size: {len(msg)}")
    pk_seed, sk_prf, top = _expanded(seed)
    secrets = prf(pk_seed, seed)
    rho = prf_msg(sk_prf, pk_seed, msg)

    d = h_msg(rho, pk_seed, top.value, msg)
    idx = digest_index(d)
    fors, signed = fors_sign(pk_seed, secrets, idx, digest_leaves(d))
    layers = []
    for layer in Layer:
        if layer is Layer.TOP:
            tree = top
        else:
            tree = build_tree(
                pk_seed,
                secrets,
                layer,
                OtsKey.of_index(layer, idx).tree,
            )
        layers.append(sign_layer(pk_seed, secrets, layer, idx, tree, signed))
        signed = tree.value
    bottom, middle, top_sig = layers
    return Signature(rho, fors, bottom, middle, top_sig)


# --- Serialization -----------------------------------------------------------


def encode_public_key(pk: PublicKey) -> bytes:
    """Encode a public key as 32 bytes, `PK.seed | PK.root`."""
    return pk.pk_seed + pk.root


def encode_signature(sig: Signature) -> bytes:
    """
    Encode a signature as 7740 bytes: the randomizer, each FORS tree's
    secret and path, then each layer's counter, chain values and path,
    from the bottom up.
    """
    out = sig.randomizer
    for opening in sig.fors:
        out += opening.secret + b"".join(opening.path)
    for layer_sig in (sig.bottom, sig.middle, sig.top):
        out += (
            to_byte(COUNTER_LEN, layer_sig.counter)
            + b"".join(layer_sig.chain_values)
            + b"".join(layer_sig.path)
        )
    return out
