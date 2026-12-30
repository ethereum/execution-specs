"""
Draft deposit deployment, block hooks and request encoding.

The caller supplies both runtimes and their provisional addresses.
A future fork can allocate the registry and deposit contracts, reset the
deposit counters before user transactions and append the receipt batches.
"""

from collections.abc import Sequence

from ethereum_types.bytes import Bytes, Bytes32
from ethereum_types.numeric import U256, Uint

from ethereum.crypto.hash import keccak256
from ethereum.exceptions import InvalidBlock
from ethereum.state import Account, Address, BlockDiff
from ethereum.state_mpt import State, apply_changes_to_state

from .fork import SYSTEM_ADDRESS, process_checked_system_transaction
from .state_tracker import (
    TransactionState,
    get_account_optional,
    incorporate_tx_into_block,
    increment_nonce,
    set_code,
    set_storage,
)
from .vm import BlockEnvironment, BlockOutput

__all__ = (
    "collect_deposit_requests",
    "install_deposit_contract",
    "install_system_registry",
    "reset_deposit_counters",
    "set_deposit_inhibited",
)

VALIDATOR_DEPOSIT_REQUEST_TYPE = b"\x07"
BUILDER_XMSS_DEPOSIT_REQUEST_TYPE = b"\x08"
VALIDATOR_TOP_UP_REQUEST_TYPE = b"\x09"
BUILDER_TOP_UP_REQUEST_TYPE = b"\x0a"
VALIDATOR_PREREGISTRATION_LOG_TAG = b"\x0b"
TOP_UP_RECORD_SIZE = 48
VALIDATOR_DEPOSIT_RECORD_SIZE = 116
VALIDATOR_PREREGISTRATION_RECORD_SIZE = VALIDATOR_DEPOSIT_RECORD_SIZE - 8
BUILDER_DEPOSIT_RECORD_SIZE = 68
MAX_VALIDATOR_DEPOSIT_REQUESTS_PER_PAYLOAD = 64
MAX_BUILDER_XMSS_DEPOSIT_REQUESTS_PER_PAYLOAD = 64

INHIBITOR_SLOT = Bytes32(bytes(32))
SET_INHIBITED_TAG = b"\x80"
REGISTRY_AUTHORITY_DOMAIN = (1).to_bytes(32, "big")
REGISTRY_VALUE_DOMAIN = bytes(32)
VALIDATOR_KEY_DOMAIN = keccak256(b"PQ validator key occupancy")
BUILDER_KEY_DOMAIN = keccak256(b"PQ builder key occupancy")
XMSS_PUBKEY_SIZE = 40


def install_system_registry(
    state: State,
    address: Address,
    runtime: Bytes,
    validator_pubkeys: Sequence[Bytes],
    builder_pubkeys: Sequence[Bytes],
) -> None:
    """
    Install the populated registry in the fork pre-state.

    Supply the migrated keys from the finalized checkpoint after
    preregistration dequeuing ends. Preserve the constructor's SYSTEM
    grant. Apply the allocation before the first block is executed;
    the installed slots are part of the pre-state, outside its BAL.
    """
    if not runtime:
        raise InvalidBlock("Empty system registry runtime")
    if state.get_account_optional(address) is not None:
        raise InvalidBlock("System registry address already occupied")

    authority_key = SYSTEM_ADDRESS.rjust(32, b"\0") + REGISTRY_AUTHORITY_DOMAIN
    storage: dict[Bytes32, U256] = {keccak256(authority_key): U256(1)}
    for domain, pubkeys in (
        (VALIDATOR_KEY_DOMAIN, validator_pubkeys),
        (BUILDER_KEY_DOMAIN, builder_pubkeys),
    ):
        for pubkey in pubkeys:
            if len(pubkey) != XMSS_PUBKEY_SIZE:
                raise InvalidBlock("Invalid migrated XMSS key size")
            key = keccak256(domain + pubkey)
            storage[keccak256(key + REGISTRY_VALUE_DOMAIN)] = U256(1)

    code_hash = keccak256(runtime)
    apply_changes_to_state(
        state,
        BlockDiff(
            account_changes={
                address: Account(Uint(1), U256(0), code_hash),
            },
            storage_changes={address: storage},
            storage_clears={address},
            code_changes={code_hash: runtime},
        ),
    )


def install_deposit_contract(
    block_env: BlockEnvironment, address: Address, runtime: Bytes
) -> None:
    """
    Allocate the selected runtime with its constructor's inhibited state.
    """
    if not runtime:
        raise InvalidBlock("Empty deposit runtime")
    state = TransactionState(parent=block_env.state)
    if get_account_optional(state, address) is not None:
        raise InvalidBlock("Deposit address already occupied")
    increment_nonce(state, address)
    set_code(state, address, runtime)
    set_storage(state, address, INHIBITOR_SLOT, U256(1))
    incorporate_tx_into_block(state, block_env.block_access_list_builder)


def set_deposit_inhibited(
    block_env: BlockEnvironment, address: Address, inhibited: bool
) -> None:
    """
    Set admission without resetting either role's counter.
    """
    _call_deposit_contract(
        block_env, address, SET_INHIBITED_TAG + bytes([int(inhibited)])
    )


def reset_deposit_counters(
    block_env: BlockEnvironment, address: Address
) -> None:
    """
    Reset both counters before processing the block's user transactions.
    """
    _call_deposit_contract(block_env, address, b"")


def _call_deposit_contract(
    block_env: BlockEnvironment, address: Address, data: Bytes
) -> None:
    """
    Require a successful deposit system call with no result or logs.
    """
    output = process_checked_system_transaction(block_env, address, data)
    if output.return_data or output.logs:
        raise InvalidBlock("Unexpected deposit system call output")


def collect_deposit_requests(
    block_output: BlockOutput, deposit_address: Address
) -> list[Bytes]:
    """
    Collect the selected deposit contract's logs into ordered batches.

    Keep receipt order within each batch. Deposits and top-ups share the
    request limit for their role. Preregistration receipts do not enter
    execution requests or use deposit capacity.
    """
    layouts = {
        VALIDATOR_DEPOSIT_REQUEST_TYPE: (VALIDATOR_DEPOSIT_RECORD_SIZE, True),
        BUILDER_XMSS_DEPOSIT_REQUEST_TYPE: (
            BUILDER_DEPOSIT_RECORD_SIZE,
            False,
        ),
        VALIDATOR_TOP_UP_REQUEST_TYPE: (TOP_UP_RECORD_SIZE, True),
        BUILDER_TOP_UP_REQUEST_TYPE: (TOP_UP_RECORD_SIZE, False),
    }
    batches: dict[Bytes, list[Bytes]] = {tag: [] for tag in layouts}
    validator_count = 0
    builder_count = 0
    for log in block_output.block_logs:
        if log.address != deposit_address or log.topics:
            continue
        request_type = log.data[:1]
        if request_type == VALIDATOR_PREREGISTRATION_LOG_TAG:
            if len(log.data) != VALIDATOR_PREREGISTRATION_RECORD_SIZE + 1:
                raise InvalidBlock("Incorrect deposit log size")
            continue
        layout = layouts.get(request_type)
        if layout is None:
            raise InvalidBlock("Unknown deposit log tag")
        size, is_validator = layout
        if len(log.data) != size + 1:
            raise InvalidBlock("Incorrect deposit log size")
        if is_validator:
            validator_count += 1
            if validator_count > MAX_VALIDATOR_DEPOSIT_REQUESTS_PER_PAYLOAD:
                raise InvalidBlock("Deposit request limit exceeded")
        else:
            builder_count += 1
            if builder_count > MAX_BUILDER_XMSS_DEPOSIT_REQUESTS_PER_PAYLOAD:
                raise InvalidBlock("Deposit request limit exceeded")
        batches[request_type].append(log.data[1:])

    return [
        request_type + b"".join(records)
        for request_type, records in batches.items()
        if records
    ]
