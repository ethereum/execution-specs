"""Execute a required System Registry migration batch."""

from ethereum_types.bytes import Bytes
from ethereum_types.numeric import Uint

from ethereum.exceptions import InvalidBlock
from ethereum.state import Address

from .fork import process_checked_system_transaction
from .vm import BlockEnvironment

BACKFILL_BATCH_SIZE = 1024


def apply_registry_backfill_batch(
    block_env: BlockEnvironment, migrator: Address, calldata: Bytes
) -> None:
    """
    Apply a batch with a budget for occupancy writes and the cursor.

    The fork supplies one batch and proof before processing user
    transactions. The migrator authenticates the batch against its
    pre-state commitment and applies the writes atomically.
    """
    output = process_checked_system_transaction(
        block_env,
        migrator,
        calldata,
        max_storage_writes=Uint(BACKFILL_BATCH_SIZE + 1),
    )
    if output.return_data or output.logs:
        raise InvalidBlock("Unexpected registry migration system call output")
