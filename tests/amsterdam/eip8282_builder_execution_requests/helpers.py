"""Shared builder request expectations."""

from execution_testing import BalStorageChange, BalStorageSlot


def slot_changes(slot: int, *changes: tuple[int, int]) -> BalStorageSlot:
    """Return `(block_access_index, post_value)` changes for one slot."""
    return BalStorageSlot(
        slot=slot,
        slot_changes=[
            BalStorageChange(block_access_index=index, post_value=value)
            for index, value in changes
        ],
    )
