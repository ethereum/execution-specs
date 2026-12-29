"""
Draft deposit deployment, block hooks and request encoding.

The caller selects the deposit variant and address. A future fork can
allocate the deposit contract, reset its counters before user transactions
and append the receipt batches after collecting the earlier request types.
"""

from ethereum_types.bytes import Bytes, Bytes32
from ethereum_types.numeric import U256

from ethereum.exceptions import InvalidBlock
from ethereum.state import Address

from .fork import process_checked_system_transaction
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
    "reset_deposit_counters",
    "set_deposit_inhibited",
)

VALIDATOR_DEPOSIT_REQUEST_TYPE = b"\x07"
BUILDER_XMSS_DEPOSIT_REQUEST_TYPE = b"\x08"
VALIDATOR_DEPOSIT_RECORD_SIZE = 116
BUILDER_DEPOSIT_RECORD_SIZE = 68
MAX_VALIDATOR_DEPOSIT_REQUESTS_PER_PAYLOAD = 64
MAX_BUILDER_XMSS_DEPOSIT_REQUESTS_PER_PAYLOAD = 64

INHIBITOR_SLOT = Bytes32(bytes(32))
SET_INHIBITED_TAG = b"\x80"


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

    Keep receipt order within each role. A malformed record or a batch
    beyond its limit invalidates the block instead of dropping a deposit.
    """
    validators: list[Bytes] = []
    builders: list[Bytes] = []
    for log in block_output.block_logs:
        if log.address != deposit_address or log.topics:
            continue
        request_type = log.data[:1]
        if request_type == VALIDATOR_DEPOSIT_REQUEST_TYPE:
            records = validators
            size = VALIDATOR_DEPOSIT_RECORD_SIZE
            limit = MAX_VALIDATOR_DEPOSIT_REQUESTS_PER_PAYLOAD
        elif request_type == BUILDER_XMSS_DEPOSIT_REQUEST_TYPE:
            records = builders
            size = BUILDER_DEPOSIT_RECORD_SIZE
            limit = MAX_BUILDER_XMSS_DEPOSIT_REQUESTS_PER_PAYLOAD
        else:
            raise InvalidBlock("Unknown deposit log tag")
        if len(log.data) != size + 1:
            raise InvalidBlock("Incorrect deposit log size")
        if len(records) >= limit:
            raise InvalidBlock("Deposit request limit exceeded")
        records.append(log.data[1:])

    return [
        request_type + b"".join(records)
        for request_type, records in (
            (VALIDATOR_DEPOSIT_REQUEST_TYPE, validators),
            (BUILDER_XMSS_DEPOSIT_REQUEST_TYPE, builders),
        )
        if records
    ]
