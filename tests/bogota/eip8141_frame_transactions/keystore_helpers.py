"""
Helpers for accounts delegated to the EIP-8141 default code, which hold
their keys as rows of the Keystore.
"""

import hashlib
from typing import Any, Dict

from execution_testing import (
    EOA,
    Account,
    Address,
    Alloc,
    Bytes,
    DelegationDesignation,
    Fork,
    Frame,
    Hash,
    Op,
)

from .spec import Spec

DEFAULT_CODE_DELEGATION = DelegationDesignation.ECDSA_DISABLED.designate(
    Spec.DEFAULT_ACCOUNT
)
"""The code of an account delegated to the default code."""

BUDGET = 200_000
"""Gas for a frame whose cost a test does not drive."""

CONTRACT_VERIFIER_GAS = 20_000
"""Execution budget of a proof frame under a contract verifier."""

ROWS_POSITION = 2
"""Storage position of the Keystore's mapping of rows."""

KEYSTORE_CODE = (
    Op.MSTORE(0, Op.CALLDATALOAD(0))
    + Op.MSTORE(32, ROWS_POSITION)
    + Op.MSTORE(32, Op.SHA3(0, 64))
    + Op.MSTORE(0, Op.CALLER)
    + Op.SSTORE(
        Op.SHA3(0, 64),
        Op.CALLDATALOAD(32),
        key_warm=False,
        original_value=0,
        new_value=1,
    )
    + Op.STOP
)
"""
A stand-in for the Keystore, whose code and interface EIP-8141 leaves open:
it writes the second word of its input as the caller's row for the id in the
first.
"""


def make_key(length: int, seed: int = 1) -> Bytes:
    """Return a key of `length` bytes, each `seed`."""
    return Bytes(bytes([seed]) * length)


def key_id(key: bytes) -> bytes:
    """Return the id that stands for `key` in the Keystore."""
    return bytes(key) if len(key) == 32 else bytes(Bytes(key).keccak256())


def row_slot(account: Address, key: bytes) -> int:
    """Return the Keystore's slot for the row of `account` for `key`."""
    rows_of_id = Bytes(key_id(key) + bytes(Hash(ROWS_POSITION))).keccak256()
    preimage = bytes(Hash(account, left_padding=True)) + bytes(rows_of_id)
    return int.from_bytes(Bytes(preimage).keccak256())


def row_value(verifier: Address, config: int = 0) -> int:
    """Return the row `config || verifier`."""
    return config << 160 | int.from_bytes(verifier)


def full_row(
    account: Address, key: bytes, verifier: Address
) -> Dict[int, int]:
    """Return the storage of the full row of `account` for `key`."""
    return {row_slot(account, key): row_value(verifier)}


def set_keystore(pre: Alloc, *rows: Dict[int, int]) -> None:
    """Put the Keystore holding `rows` in the pre-state."""
    storage: Dict[int, int] = {}
    for row in rows:
        storage.update(row)
    pre[Spec.KEYSTORE] = Account(nonce=1, code=KEYSTORE_CODE, storage=storage)


def fund_default_code_account(
    pre: Alloc,
    designation: DelegationDesignation = DelegationDesignation.ECDSA_DISABLED,
) -> EOA:
    """
    Return an account delegated to the default code, or, with another
    `designation`, one delegated by it to the default account.
    """
    return pre.fund_eoa(
        delegation=Spec.DEFAULT_ACCOUNT, delegation_designation=designation
    )


def key_proof(
    verifier: Address, key: bytes, *, msg_length: int = 32, **overrides: Any
) -> Frame:
    """
    Return a proof frame claiming `key` under `verifier`, a contract that
    accepts every proof, over the signature hash of `msg_length` bytes, or
    over the `msg` that `overrides` give.
    """
    overrides.setdefault("gas_limit", CONTRACT_VERIFIER_GAS)
    if "msg" not in overrides:
        overrides["msg_length"] = msg_length
    return Frame.proof(key=key, proof=b"", target=verifier, **overrides)


def row_read_gas(
    fork: Fork, *, keystore_warm: bool = False, row_warm: bool = False
) -> int:
    """
    Return the gas the default code pays to read a row: the access of the
    Keystore's account and that of the slot.
    """
    account = Op.BALANCE.with_metadata(address_warm=keystore_warm)
    slot = Op.SLOAD.with_metadata(key_warm=row_warm)
    return account.gas_cost(fork) + slot.gas_cost(fork)


def write_row_frame(
    fork: Fork, key: bytes, row: int, **overrides: Any
) -> Frame:
    """
    Return the `SENDER` frame that calls the Keystore to write `row`, a new
    one, for `key`.
    """
    fields: Dict[str, Any] = {
        "target": Spec.KEYSTORE,
        "data": key_id(key) + row.to_bytes(32, "big"),
        "gas_limit": BUDGET,
        "state_gas_limit": BUDGET,
        "state_gas_used": KEYSTORE_CODE.state_cost(fork),
        "pin_gas": False,
    }
    fields.update(overrides)
    return Frame.sender(**fields)


def call_message(account: Address, data: bytes, length: int = 40) -> Bytes:
    """
    Return the first `length` bytes of the message that a key of `account`
    signs to authorize a call with `data`.
    """
    preimage = b"\x19\x00" + bytes(account) + bytes(data)
    return Bytes(hashlib.shake_256(preimage).digest(40)[:length])


def is_valid_signature_data(
    signed_hash: bytes,
    name: bytes,
    *,
    offset: int = 64,
    length: int | None = None,
) -> Bytes:
    """
    Return the input of `isValidSignature` for `signed_hash` and the key
    `name`, padded to whole words, declaring `offset` and `length` for the
    name.
    """
    if length is None:
        length = len(name)
    return Bytes(
        Spec.ERC1271_SELECTOR
        + bytes(signed_hash)
        + offset.to_bytes(32, "big")
        + length.to_bytes(32, "big")
        + bytes(name)
        + bytes(-len(name) % 32)
    )


def vouch_data(key: int, value: int = 1, *, name: bytes = b"") -> Bytes:
    """
    Return the input of the vouch operation, naming the account's key
    `name`.
    """
    return Bytes(
        Spec.VOUCH_SELECTOR
        + key.to_bytes(32, "big")
        + value.to_bytes(32, "big")
        + bytes(name)
    )
