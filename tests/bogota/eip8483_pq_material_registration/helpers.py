"""Helpers shared by the EIP-8483 tests."""

from collections.abc import Sequence
from pathlib import Path

import pytest
from execution_testing import (
    Address,
    BalStorageChange,
    BalStorageSlot,
    BuilderPQRegistrationRequest,
    FeeSystemContractRequest,
    ValidatorPQRegistrationRequest,
)

PQRequestClass = (
    type[ValidatorPQRegistrationRequest] | type[BuilderPQRegistrationRequest]
)
"""Either request class, both of which build requests from a proof."""

PQ_REQUEST_CLASSES: tuple[PQRequestClass, ...] = (
    ValidatorPQRegistrationRequest,
    BuilderPQRegistrationRequest,
)
"""The request classes of the two registration predeploys."""

with_both_registrations = pytest.mark.with_all_system_contract_request_types(
    selector=lambda request_class: request_class in PQ_REQUEST_CLASSES
)
"""Parametrize a test with the validator and the builder request classes."""

FACTORY_DEPLOYMENT_NAMES: dict[PQRequestClass, str] = {
    ValidatorPQRegistrationRequest: "validator_pq_registration",
    BuilderPQRegistrationRequest: "builder_pq_registration",
}
"""The prefix of each predeploy's `*_factory_deploy.json` file."""


def factory_deployment_path(request_class: PQRequestClass) -> Path:
    """
    Return the file with the EIP-7997 factory deployment of
    `request_class`'s predeploy, which has the init code of sys-asm.
    """
    name = FACTORY_DEPLOYMENT_NAMES[request_class]
    return Path(__file__).parent / f"{name}_factory_deploy.json"


def slot_changes(slot: int, *changes: tuple[int, int]) -> BalStorageSlot:
    """Return `(block_access_index, post_value)` changes for one slot."""
    return BalStorageSlot(
        slot=slot,
        slot_changes=[
            BalStorageChange(block_access_index=index, post_value=value)
            for index, value in changes
        ],
    )


def record_storage(
    record: FeeSystemContractRequest, queue_index: int
) -> dict[int, int]:
    """
    Return the slots the predeploy writes for `record` at `queue_index`.

    Slot 0 holds the 20-byte `source_address` right-aligned (as `CALLER`
    leaves it); the remaining slots pack `pubkey ++ pq_data` into 32-byte
    words, right-padded with zeros in the final slot (120 B -> 4 slots with 8
    trailing zero bytes for validators, 84 B -> 3 slots with 12 trailing zero
    bytes for builders). The signature that follows them in calldata is never
    stored.
    """
    serialized = bytes(record)
    source, data = serialized[:20], serialized[20:]
    # Right-pad the final slot with zeros (`ljust` does not truncate,
    # so assert the payload fits in the remaining slots).
    data_width = 32 * (record.slots_per_request - 1)
    words = data.ljust(data_width, b"\0")
    assert len(words) == data_width
    values = [int.from_bytes(source, "big")] + [
        int.from_bytes(words[i : i + 32], "big")
        for i in range(0, len(words), 32)
    ]
    return dict(zip(record.record_slots(queue_index, 1), values, strict=True))


def seeded_records(
    request_class: type[FeeSystemContractRequest], count: int
) -> list[FeeSystemContractRequest]:
    """
    Return `count` records to put in a predeploy's pre-state, none of them
    from a source that registers in the tests. Each has a source of its own,
    so they all differ, even the builder ones that share a proof.
    """
    return [
        request_class.from_index(index).with_source_address(
            Address(0x5EED0000 + index)
        )
        for index in range(count)
    ]


def queue_storage(
    records: Sequence[FeeSystemContractRequest], *, head: int = 0
) -> dict[int, int]:
    """
    Return the storage of a queue whose items from `head` on are `records`,
    leaving out the slots that hold zero.
    """
    request_class = type(records[0])
    storage = {
        request_class.queue_head_slot: head,
        request_class.queue_tail_slot: head + len(records),
    }
    for index, record in enumerate(records, start=head):
        storage |= record_storage(record, index)
    return {slot: value for slot, value in storage.items() if value != 0}
