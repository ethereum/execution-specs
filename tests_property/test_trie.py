"""Properties of the shared Merkle Patricia Trie implementation."""

import random
from typing import Dict, List, Optional, Tuple

import pytest
import rlp as reference_rlp  # type: ignore[import-untyped]
from ethereum_types.bytes import Bytes, Bytes32
from ethereum_types.numeric import U256
from execution_testing.base_types import EmptyTrieRoot
from hypothesis import assume, given, target
from hypothesis import strategies as st
from trie import HexaryTrie

from ethereum.crypto.hash import keccak256
from ethereum.merkle_patricia_trie import (
    Trie,
    copy_trie,
    root,
    trie_get,
    trie_set,
)
from ethereum.state import Account, Address

from .strategies import addresses, u256s, uints

secured = st.booleans()


def trie_items(
    max_items: int = 32,
) -> st.SearchStrategy[List[Tuple[Bytes, Bytes]]]:
    """
    Return `(key, value)` lists with unique keys, many sharing a prefix so
    the trie gets branch and extension nodes.
    """
    clustered_keys = st.lists(
        st.sampled_from([0x00, 0x01, 0x10, 0x11, 0xFF]),
        min_size=1,
        max_size=4,
    ).map(bytes)
    keys = st.one_of(
        clustered_keys,
        st.binary(min_size=1, max_size=8),
    ).map(Bytes)
    values = st.binary(min_size=1, max_size=32).map(Bytes)
    return st.dictionaries(keys, values, max_size=max_items).map(
        lambda d: list(d.items())
    )


def make_trie(
    is_secured: bool, items: List[Tuple[Bytes, Bytes]]
) -> Trie[Bytes, Bytes]:
    """Build a trie from (key, value) items."""
    trie: Trie[Bytes, Bytes] = Trie(secured=is_secured, default=Bytes(b""))
    for key, value in items:
        trie_set(trie, key, value)
    return trie


def py_trie_root(is_secured: bool, items: List[Tuple[Bytes, Bytes]]) -> bytes:
    """Return py-trie's root, hashing each key first in a secured trie."""
    reference = HexaryTrie(db={})
    for key, value in items:
        reference.set(keccak256(key) if is_secured else key, value)
    return reference.root_hash


@given(is_secured=secured, items=trie_items(max_items=64))
def test_root_matches_py_trie(
    is_secured: bool, items: List[Tuple[Bytes, Bytes]]
) -> None:
    """
    The root of any trie matches py-trie's, with keys hashed first in a
    secured trie.
    """
    target(len(items), label="items in the trie")
    assert root(make_trie(is_secured, items)) == py_trie_root(
        is_secured, items
    )


@given(
    keys=st.lists(
        st.binary(min_size=1, max_size=4).map(Bytes),
        min_size=1,
        max_size=3,
        unique=True,
    ),
    fill=st.integers(0, 255),
)
def test_nodes_around_32_bytes_match_py_trie(
    keys: List[Bytes], fill: int
) -> None:
    """
    As the first value grows, its leaf's encoding passes 32 bytes, where
    the leaf stops being inlined in its parent and is hashed instead, and
    the root still matches py-trie's.
    """
    for size in range(1, 41):
        items = [(keys[0], Bytes(bytes([fill]) * size))]
        items += [(key, Bytes(b"\x01")) for key in keys[1:]]
        assert root(make_trie(False, items)) == py_trie_root(False, items)


@given(is_secured=secured, items=trie_items(), seed=st.randoms())
def test_root_is_insertion_order_independent(
    is_secured: bool, items: List[Tuple[Bytes, Bytes]], seed: random.Random
) -> None:
    """The root commits to contents, not insertion order."""
    # Bigger tries have deeper branch and extension nodes to reorder.
    target(len(items), label="items in the trie")
    shuffled = items[:]
    seed.shuffle(shuffled)
    assert root(make_trie(is_secured, items)) == root(
        make_trie(is_secured, shuffled)
    )


@given(
    is_secured=secured,
    items=trie_items(),
    extra_key=st.binary(min_size=1, max_size=8).map(Bytes),
    extra_value=st.binary(min_size=1, max_size=32).map(Bytes),
)
def test_setting_the_default_deletes(
    is_secured: bool,
    items: List[Tuple[Bytes, Bytes]],
    extra_key: Bytes,
    extra_value: Bytes,
) -> None:
    """
    Storing the default value removes the key: inserting a key and setting
    it back restores the root, and setting every key back leaves the empty
    trie root.
    """
    trie = make_trie(is_secured, items)
    assume(trie_get(trie, extra_key) == trie.default)
    original_root = root(trie)
    trie_set(trie, extra_key, extra_value)
    trie_set(trie, extra_key, trie.default)
    assert root(trie) == original_root

    for key, _ in items:
        trie_set(trie, key, trie.default)
    assert root(trie) == EmptyTrieRoot


@given(is_secured=secured, items=trie_items())
def test_copy_preserves_root_and_isolates_mutation(
    is_secured: bool, items: List[Tuple[Bytes, Bytes]]
) -> None:
    """A copy shares the root but not subsequent mutations."""
    trie = make_trie(is_secured, items)
    original_root = root(trie)
    copied = copy_trie(trie)
    assert root(copied) == original_root
    trie_set(copied, Bytes(b"\xde\xad"), Bytes(b"\xbe\xef"))
    assert root(trie) == original_root


@given(
    is_secured=secured,
    items=trie_items(),
    absent=st.binary(min_size=1, max_size=8).map(Bytes),
)
def test_get_returns_what_was_set(
    is_secured: bool, items: List[Tuple[Bytes, Bytes]], absent: Bytes
) -> None:
    """
    A key reads back the value last set for it, whatever is set after, and
    a key that was never set, or was set to the default, reads the default.
    """
    assume(absent not in dict(items))
    trie: Trie[Bytes, Bytes] = Trie(secured=is_secured, default=Bytes(b""))
    for key, value in items:
        trie_set(trie, key, value)
        assert trie_get(trie, key) == value
    for key, value in items:
        assert trie_get(trie, key) == value
    assert trie_get(trie, absent) == trie.default
    for key, _ in items[:1]:
        trie_set(trie, key, trie.default)
        assert trie_get(trie, key) == trie.default


def test_root_refuses_a_value_that_encodes_to_nothing() -> None:
    """
    An empty value marks an absent key in the trie's nodes, so the root of
    a trie that holds one is refused.
    """
    trie: Trie[Bytes, Bytes] = Trie(secured=False, default=Bytes(b"none"))
    trie_set(trie, Bytes(b"key"), Bytes(b""))
    with pytest.raises(AssertionError):
        root(trie)


Slots = Dict[Bytes32, U256]

accounts = st.builds(
    Account,
    nonce=uints(),
    balance=u256s(),
    code_hash=st.binary(min_size=32, max_size=32).map(Bytes32),
)
slots = st.dictionaries(
    st.binary(min_size=32, max_size=32).map(Bytes32),
    # A slot that holds zero is absent from the trie.
    u256s().filter(lambda value: value != U256(0)),
    max_size=4,
)


def py_trie_storage_root(storage: Slots) -> bytes:
    """
    Return py-trie's root of an account's storage: each key hashed, and
    each value the RLP of the integer (Yellow Paper, section 4.1).
    """
    reference = HexaryTrie(db={})
    for key, value in storage.items():
        reference.set(keccak256(key), reference_rlp.encode(int(value)))
    return reference.root_hash


@given(state=st.dictionaries(addresses(), st.tuples(accounts, slots)))
def test_state_root_matches_py_trie(
    state: Dict[Address, Tuple[Account, Slots]],
) -> None:
    """
    The root of a trie of accounts, each with its own storage trie, matches
    py-trie's over the Yellow Paper's encoding of an account (section 4.1):
    the RLP of its nonce, balance, storage root and code hash, encoded here
    by py-trie's own RLP library and not the spec's.
    """
    target(len(state), label="accounts in the trie")
    account_trie: Trie[Address, Optional[Account]] = Trie(
        secured=True, default=None
    )
    storage_tries: Dict[Address, Trie[Bytes32, U256]] = {}
    reference = HexaryTrie(db={})
    for address, (account, storage) in state.items():
        trie_set(account_trie, address, account)
        storage_tries[address] = Trie(secured=True, default=U256(0))
        for key, value in storage.items():
            trie_set(storage_tries[address], key, value)
        encoded = reference_rlp.encode(
            [
                int(account.nonce),
                int(account.balance),
                py_trie_storage_root(storage),
                bytes(account.code_hash),
            ]
        )
        reference.set(keccak256(address), encoded)

    assert reference.root_hash == root(
        account_trie, lambda address: root(storage_tries[address])
    )
