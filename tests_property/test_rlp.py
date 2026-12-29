"""
Properties of how the spec RLP-encodes and decodes its transactions and
their receipts.

Transactions are compared with the framework's own encoding of the same
transaction, which is written apart from `src/`.
"""

from types import ModuleType
from typing import Any, List

import pytest
from ethereum_rlp import rlp
from ethereum_rlp.exceptions import DecodingError
from ethereum_types.bytes import Bytes, Bytes32, Bytes256
from ethereum_types.numeric import Uint
from execution_testing import TransactionType
from execution_testing.forks import Fork
from hypothesis import given
from hypothesis import strategies as st

from ethereum.exceptions import InvalidBlock
from ethereum_spec_tools.forks import Hardfork

from .forks import requires, targets
from .spec_api import (
    SINGLE_CALL_TYPES,
    decode_transaction,
    encode_transaction,
    single_call_classes,
    spec_transaction,
    transaction_hash,
    transaction_types,
    type_byte,
    zeroed,
)
from .strategies import (
    MAX_U64,
    addresses,
    aim_at,
    bytes_data,
    framework_txs,
    ints,
)

# Yellow Paper, Appendix B: a string this long or longer takes a long
# length prefix. Every signed transaction is already a long list.
LONG_STRING = 56
# EIP-2718: a first byte up to this one is a transaction type, not RLP.
LAST_TYPE_BYTE = 0x7F

# EIP-2718: a first byte past the type range starts an RLP string or 0xff,
# and starts neither a typed transaction nor a legacy one, an RLP list.
NEITHER_FIRST_BYTES = [*range(LAST_TYPE_BYTE + 1, 0xC0), 0xFF]


def test_transaction_types_match_the_framework(
    fork: Fork, transactions: ModuleType
) -> None:
    """The spec defines exactly the transaction types the framework lists."""
    spec_type_bytes = [
        type_byte(tx_type) for tx_type in transaction_types(transactions)
    ]
    assert sorted(spec_type_bytes) == sorted(fork.tx_types())


def decodes_legacy_bytes(fork: Fork) -> bool:
    """
    Return whether the spec decodes a legacy transaction from its bytes.

    From EIP-7928 on admission takes each transaction as the bytes the
    block holds. Before it the block's RLP decoding yields a legacy
    transaction, and only a typed one goes through the decoding function.
    """
    return fork.header_bal_hash_required()


def has_type(ty: int) -> pytest.MarkDecorator:
    """Return a mark that runs a test only on forks with type `ty`."""
    return requires(lambda fork: ty in fork.tx_types())


def each_transaction_type() -> List[Any]:
    """
    Return every transaction type as a parameter for forks that have it. A
    typed transaction also checks the function that decodes it, which a
    legacy one, an RLP list, does not go through.
    """
    decodes = targets("transactions.decode_transaction")
    return [
        pytest.param(
            ty,
            id=ty.name.lower(),
            marks=[has_type(ty)]
            if ty == TransactionType.LEGACY
            else [has_type(ty), decodes],
        )
        for ty in SINGLE_CALL_TYPES
    ]


@targets("transactions.get_transaction_hash")
@pytest.mark.parametrize("tx_type", each_transaction_type())
@given(data=st.data())
def test_transaction_encoding_matches_the_framework(
    fork: Fork, transactions: ModuleType, data: st.DataObject, tx_type: int
) -> None:
    """
    Every transaction type encodes to the framework's encoding of the same
    transaction, hashes to the framework's hash, and decodes back to itself.
    """
    framework = data.draw(framework_txs(fork, [tx_type]))
    aim_at(len(framework.data), LONG_STRING, "calldata near a long prefix")
    tx = spec_transaction(transactions, framework)
    assert encode_transaction(transactions, tx) == framework.rlp()
    assert transaction_hash(transactions, tx) == framework.hash
    decoded = decode_transaction(
        transactions,
        framework.rlp(),
        legacy_from_bytes=decodes_legacy_bytes(fork),
    )
    assert decoded == tx


@targets("transactions.decode_transaction")
@given(payload=st.binary(max_size=8))
def test_decoding_rejects_unknown_types(
    fork: Fork, spec: Hardfork, transactions: ModuleType, payload: bytes
) -> None:
    """
    An encoding that starts with any byte in the transaction type range
    that is not one of the fork's types is rejected.
    """
    unknown_types = [
        byte
        for byte in range(LAST_TYPE_BYTE + 1)
        if byte == 0 or byte not in fork.tx_types()
    ]
    for unknown in unknown_types:
        with pytest.raises(spec.module("exceptions").TransactionTypeError):
            transactions.decode_transaction(Bytes([unknown]) + payload)


@targets("transactions.decode_transaction")
def test_decoding_rejects_an_empty_encoding(transactions: ModuleType) -> None:
    """An empty encoding is no transaction."""
    with pytest.raises(InvalidBlock):
        transactions.decode_transaction(Bytes(b""))


@targets("transactions.decode_transaction")
@given(
    first=st.one_of(
        st.sampled_from([0x80, 0xBF, 0xFF]),
        st.sampled_from(NEITHER_FIRST_BYTES),
    ),
    payload=st.binary(max_size=8),
)
def test_decoding_rejects_bytes_that_start_neither_kind(
    spec: Hardfork, transactions: ModuleType, first: int, payload: bytes
) -> None:
    """
    An encoding whose first byte starts neither a transaction type nor an
    RLP list is rejected on every fork with typed transactions.
    """
    with pytest.raises(spec.module("exceptions").TransactionTypeError):
        transactions.decode_transaction(Bytes([first]) + payload)


# EIP-2718: the first and last bytes that start an RLP list, and the two
# either side of the step from a short list to a long one.
LIST_FIRST_BYTES = [0xC0, 0xF7, 0xF8, 0xFE]


@targets("transactions.decode_transaction")
@requires(decodes_legacy_bytes)
@given(
    first=st.one_of(
        st.sampled_from(LIST_FIRST_BYTES),
        st.integers(LIST_FIRST_BYTES[0], LIST_FIRST_BYTES[-1]),
    ),
    # Too short to hold the nine fields of a legacy transaction.
    payload=st.binary(max_size=8),
)
def test_decoding_reads_an_rlp_list_as_a_legacy_transaction(
    transactions: ModuleType, first: int, payload: bytes
) -> None:
    """
    An encoding whose first byte starts an RLP list is read as a legacy
    transaction, so one that holds no transaction fails as RLP and not as
    an unknown type.
    """
    with pytest.raises(DecodingError):
        transactions.decode_transaction(Bytes([first]) + payload)


receipt_logs = st.lists(
    st.tuples(
        addresses(),
        st.lists(st.binary(min_size=32, max_size=32), max_size=4),
        bytes_data(max_size=64),
    ),
    max_size=3,
)


@targets("blocks.encode_receipt", "blocks.decode_receipt")
@given(
    data=st.data(),
    succeeded=st.booleans(),
    gas_used=ints(MAX_U64),
    bloom=st.binary(min_size=256, max_size=256),
    logs=receipt_logs,
)
def test_receipt_encoding_carries_the_transaction_type(
    spec: Hardfork,
    transactions: ModuleType,
    data: st.DataObject,
    succeeded: bool,
    gas_used: int,
    bloom: bytes,
    logs: List[Any],
) -> None:
    """
    A receipt is the RLP list of its status, gas used, bloom and logs
    (EIP-658), after its transaction's type byte unless that transaction
    is a legacy one (EIP-2718), and decodes back to itself.
    """
    blocks = spec.module("blocks")
    tx_type = data.draw(st.sampled_from(single_call_classes(transactions)))
    receipt = blocks.Receipt(
        succeeded=succeeded,
        cumulative_gas_used=Uint(gas_used),
        bloom=Bytes256(bloom),
        logs=tuple(
            blocks.Log(address, tuple(map(Bytes32, topics)), log_data)
            for address, topics, log_data in logs
        ),
    )
    payload = rlp.encode(
        [
            Uint(int(succeeded)),
            Uint(gas_used),
            bloom,
            [
                [address, topics, log_data]
                for address, topics, log_data in logs
            ],
        ]
    )

    encoded = blocks.encode_receipt(zeroed(tx_type), receipt)

    if type_byte(tx_type) == TransactionType.LEGACY:
        assert rlp.encode(encoded) == payload
    else:
        assert encoded == bytes([type_byte(tx_type)]) + payload
    assert blocks.decode_receipt(encoded) == receipt
