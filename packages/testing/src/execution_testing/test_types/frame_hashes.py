"""
Tree hashes of [EIP-8141](https://eips.ethereum.org/EIPS/eip-8141) frame
transactions and their receipts.

The functions take the decoded RLP payload that the hashes are derived from,
either as decoded from bytes or as `RLPSerializable.to_list` returns it.
"""

from typing import Any, List

import ethereum_rlp as eth_rlp
from ethereum.crypto.hash import Hash40
from ethereum.utils import ssz
from ethereum_rlp.exceptions import RLPException
from ethereum_types.bytes import Bytes4

from execution_testing.base_types import Bytes, claim_length
from execution_testing.base_types.frame_types import FrameMode

FRAME_TX_TYPE = 0x06
"""Type byte of a frame transaction and of its receipt."""

DOMAIN_FRAME_TX = Bytes4(bytes.fromhex("06000008"))
"""Domain type of a frame transaction's signature hash."""


def _uint(item: Any) -> int:
    """Return an integer of the payload."""
    if isinstance(item, (bytes, bytearray)):
        return int.from_bytes(item, "big")
    return int(item)


def _uint_root(item: Any, size: int) -> Hash40:
    """
    Return the root of an integer `size` bytes wide.

    An integer too wide for its field makes the transaction invalid, so it
    has no root. It is cut to its low bytes, which lets a test still sign and
    send such a transaction.
    """
    return ssz.uint_root(_uint(item) % (1 << (8 * size)), size)


def _bytes_root(item: Any, size: int) -> Hash40:
    """
    Return the root of a byte string of `size` bytes, cutting or padding one
    of another length, which makes the transaction invalid, to that size.
    """
    return ssz.to_chunk(bytes(item)[:size])


def _gas_amounts_root(items: Any) -> Hash40:
    execution, state = items
    return ssz.progressive_container_root(
        [_uint_root(execution, 8), _uint_root(state, 8)]
    )


def _frame_root(items: Any) -> Hash40:
    mode, flags, target, limits, value, data = items
    data = bytes(data)
    if _uint(mode) == FrameMode.PROOF:
        end = claim_length(data)
        data = data[:end] + (len(data) - end).to_bytes(4, "big")
    frame_root = ssz.progressive_container_root(
        [
            _uint_root(mode, 1),
            _uint_root(flags, 1),
            _bytes_root(target, 20),
            _gas_amounts_root(limits),
            _uint_root(value, 32),
            ssz.progressive_byte_list_root(Bytes(data)),
        ]
    )
    return ssz.compatible_union_root(1, frame_root)


def transaction_payload_root(payload: List[Any]) -> Hash40:
    """Return the root of a frame transaction without its proofs."""
    chain_id, nonce_keys, nonce, sender, frames, fees, blob_hashes = payload
    max_fee, max_priority_fee_per_gas = fees
    payload_root = ssz.progressive_container_root(
        [
            _uint_root(chain_id, 32),
            ssz.progressive_list_root(
                [_uint_root(key, 32) for key in nonce_keys]
            ),
            _uint_root(nonce, 8),
            _bytes_root(sender, 20),
            ssz.progressive_list_root([_frame_root(f) for f in frames]),
            ssz.progressive_container_root(
                [
                    _uint_root(max_fee, 16),
                    _uint_root(max_priority_fee_per_gas, 16),
                ]
            ),
            ssz.progressive_list_root(
                [_bytes_root(blob_hash, 32) for blob_hash in blob_hashes]
            ),
        ]
    )
    return ssz.compatible_union_root(1, payload_root)


def transaction_root(payload: List[Any]) -> Hash40:
    """Return the root of a frame transaction, its proofs included."""
    proofs = []
    for mode, _, _, _, _, data in payload[4]:
        if _uint(mode) == FrameMode.PROOF:
            proofs.append(Bytes(bytes(data)[claim_length(data) :]))
    return ssz.container_root(
        [
            transaction_payload_root(payload),
            ssz.progressive_list_root(
                [ssz.progressive_byte_list_root(proof) for proof in proofs]
            ),
        ]
    )


def signature_hash_40(payload: List[Any]) -> Hash40:
    """
    Return the 40-byte signature hash of a frame transaction, whose first 32
    bytes are its canonical signature hash and its transaction hash.
    """
    return ssz.signing_hash(transaction_payload_root(payload), DOMAIN_FRAME_TX)


def _log_root(items: Any) -> Hash40:
    address, topics, data = items
    return ssz.container_root(
        [
            _bytes_root(address, 20),
            ssz.list_root([_bytes_root(topic, 32) for topic in topics], 4),
            ssz.progressive_byte_list_root(Bytes(data)),
        ]
    )


def receipt_root(payload: List[Any]) -> Hash40:
    """Return the root of a frame transaction's receipt."""
    cumulative_gas_used, payer, frame_receipts = payload
    frame_receipt_roots = []
    for status, gas_used, logs in frame_receipts:
        frame_receipt_root = ssz.progressive_container_root(
            [
                _uint_root(status, 1),
                _gas_amounts_root(gas_used),
                ssz.progressive_list_root([_log_root(log) for log in logs]),
            ]
        )
        frame_receipt_roots.append(
            ssz.compatible_union_root(1, frame_receipt_root)
        )
    root = ssz.progressive_container_root(
        [
            _uint_root(cumulative_gas_used, 8),
            _bytes_root(payer, 20),
            ssz.progressive_list_root(frame_receipt_roots),
        ]
    )
    return ssz.compatible_union_root(1, root)


def transaction_trie_value(transaction: bytes) -> Bytes:
    """
    Return the value the transactions trie holds for an encoded
    `transaction`: the encoding itself, or the type and the root of a frame
    transaction.

    A frame transaction that does not decode has no root, and no valid block
    holds it, so it stands for itself.
    """
    if transaction[:1] != bytes([FRAME_TX_TYPE]):
        return Bytes(transaction)
    try:
        payload = eth_rlp.decode(transaction[1:])
        assert isinstance(payload, list)
        root = transaction_root(payload)
    except (RLPException, AssertionError, TypeError, ValueError):
        return Bytes(transaction)
    return Bytes(bytes([FRAME_TX_TYPE]) + root)
