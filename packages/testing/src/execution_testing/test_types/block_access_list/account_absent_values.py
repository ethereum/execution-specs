"""
BalAccountAbsentValues class for BAL testing.

This module provides a unified class for specifying explicit absent values
in Block Access Lists. This class uses the same change classes as
BalAccountChanges to specify specific values that should NOT exist in the BAL.
For checking complete absence, use BalAccountExpectation with empty lists
instead.
"""

from typing import Any, Callable, List

from pydantic import Field, model_validator

from execution_testing.base_types import CamelModel, StorageKey

from .account_changes import (
    BalAccountChange,
    BalBalanceChange,
    BalCodeChange,
    BalNonceChange,
    BalStorageSlot,
    remap_change_indices,
)
from .exceptions import BlockAccessListValidationError

EMPTY_LIST_ERROR_MSG = (
    "Empty lists are not allowed. This would mean 'check for any change' and "
    "is bad practice. Instead, use the `BalAccountExpectation` to define "
    "explicit, expected changes."
)


class BalAccountAbsentValues(CamelModel):
    """
    Represents explicit absent value expectations for a specific account
    in a block.

    This class specifies specific changes that should NOT exist in the BAL
    for a given account.

    IMPORTANT: This class is for checking that specific values are absent,
    NOT for checking that entire categories are empty. For complete
    absence checks (e.g., "no nonce changes at all"), use
    BalAccountExpectation with empty lists instead.

    The validation works by checking that none of the specified
    explicit changes exist in the actual BAL.

    Example:
        # Forbid specific nonce change at tx 1 with post_nonce=5, and specific
        # storage change
        absent_values = BalAccountAbsentValues(
            nonce_changes=[
                # Forbid exact nonce change at this tx
                BalNonceChange(block_access_index=1, post_nonce=5),
            ],
            storage_changes=[
                BalStorageSlot(
                    slot=0x42,
                    slot_changes=[
                        # Forbid exact storage change at this slot and tx
                        BalStorageChange(block_access_index=2, post_value=0x99)
                    ],
                )
            ],
        )

    For checking complete absence:
        # Use BalAccountExpectation with empty lists instead
        expectation = BalAccountExpectation(
            nonce_changes=[],  # Expect NO nonce changes at all
            storage_changes=[],  # Expect NO storage changes at all
        )

    """

    nonce_changes: List[BalNonceChange] = Field(
        default_factory=list,
        description="List of nonce changes that should NOT exist in the BAL. "
        "Validates that none of these changes are present.",
    )
    balance_changes: List[BalBalanceChange] = Field(
        default_factory=list,
        description=(
            "List of balance changes that should NOT exist in the BAL. "
            "Validates that none of these changes are present."
        ),
    )
    code_changes: List[BalCodeChange] = Field(
        default_factory=list,
        description="List of code changes that should NOT exist in the BAL. "
        "Validates that none of these changes are present.",
    )
    storage_changes: List[BalStorageSlot] = Field(
        default_factory=list,
        description=(
            "List of storage slots/changes that should NOT exist in the BAL. "
            "Validates that none of these changes are present."
        ),
    )
    storage_reads: List[StorageKey] = Field(
        default_factory=list,
        description="List of storage slots that should NOT be read.",
    )

    @model_validator(mode="after")
    def validate_specific_absences_only(self) -> "BalAccountAbsentValues":
        """Ensure absence fields contain specific values, not empty checks."""
        # at least one field must have content
        if not any(
            [
                self.nonce_changes,
                self.balance_changes,
                self.code_changes,
                self.storage_changes,
                self.storage_reads,
            ]
        ):
            raise ValueError(
                "At least one absence field must be specified. "
                "`BalAccountAbsentValues` is for checking specific forbidden "
                f"values. {EMPTY_LIST_ERROR_MSG}"
            )

        # check that no fields are explicitly set to empty lists
        field_checks = [
            ("nonce_changes", self.nonce_changes),
            ("balance_changes", self.balance_changes),
            ("code_changes", self.code_changes),
            ("storage_changes", self.storage_changes),
            ("storage_reads", self.storage_reads),
        ]

        for field_name, field_value in field_checks:
            if field_name in self.model_fields_set and field_value == []:
                raise ValueError(
                    f"`BalAccountAbsentValues.{field_name}` cannot be an "
                    f"empty list. {EMPTY_LIST_ERROR_MSG}"
                )

        # validate that storage_changes don't have empty slot_changes
        for storage_slot in self.storage_changes:
            if not storage_slot.slot_changes:
                raise ValueError(
                    f"`BalAccountAbsentValues.storage_changes"
                    f"[{storage_slot.slot}].slot_changes` cannot be an empty "
                    f"list. {EMPTY_LIST_ERROR_MSG}"
                )

        return self

    def with_remapped_indices(
        self, remap: Callable[[int], int]
    ) -> "BalAccountAbsentValues":
        """Return these absent values with their indices remapped."""
        return self.model_copy(
            update={
                "nonce_changes": remap_change_indices(
                    self.nonce_changes, remap
                ),
                "balance_changes": remap_change_indices(
                    self.balance_changes, remap
                ),
                "code_changes": remap_change_indices(self.code_changes, remap),
                "storage_changes": [
                    slot.with_remapped_indices(remap)
                    for slot in self.storage_changes
                ],
            }
        )

    @staticmethod
    def _validate_forbidden_changes(
        actual_changes: List,
        forbidden_changes: List,
        match_fn: Any,
        error_msg_fn: Any,
    ) -> None:
        for actual in actual_changes:
            for forbidden in forbidden_changes:
                if match_fn(actual, forbidden):
                    raise BlockAccessListValidationError(error_msg_fn(actual))

    def validate_against(self, account: BalAccountChange) -> None:
        """
        Validate that the account does not contain the forbidden changes
        specified in this object.

        Args:
            account: The BalAccountChange to validate against

        Raises:
            BlockAccessListValidationError: If any forbidden changes are found

        """
        self._validate_forbidden_changes(
            account.nonce_changes,
            self.nonce_changes,
            lambda a, f: (
                a.block_access_index == f.block_access_index
                and a.post_nonce == f.post_nonce
            ),
            lambda a: (
                f"Unexpected nonce change found at tx {a.block_access_index}"
            ),
        )
        self._validate_forbidden_changes(
            account.balance_changes,
            self.balance_changes,
            lambda a, f: (
                a.block_access_index == f.block_access_index
                and a.post_balance == f.post_balance
            ),
            lambda a: (
                f"Unexpected balance change found at tx {a.block_access_index}"
            ),
        )
        self._validate_forbidden_changes(
            account.code_changes,
            self.code_changes,
            lambda a, f: (
                a.block_access_index == f.block_access_index
                and a.new_code == f.new_code
                and a.new_code_hash == f.new_code_hash
            ),
            lambda a: (
                f"Unexpected code change found at tx {a.block_access_index}"
            ),
        )

        for forbidden_storage_slot in self.storage_changes:
            for actual_storage_slot in account.storage_changes:
                if actual_storage_slot.slot == forbidden_storage_slot.slot:
                    slot_id = actual_storage_slot.slot
                    self._validate_forbidden_changes(
                        actual_storage_slot.slot_changes,
                        forbidden_storage_slot.slot_changes,
                        lambda a, f: (
                            a.block_access_index == f.block_access_index
                            and a.post_value == f.post_value
                        ),
                        lambda a, slot=slot_id: (
                            f"Unexpected storage change found at slot {slot} "
                            f"in tx {a.block_access_index}"
                        ),
                    )

        for forbidden_read in self.storage_reads:
            for actual_read in account.storage_reads:
                if actual_read == forbidden_read:
                    raise BlockAccessListValidationError(
                        f"Unexpected storage read found at slot {actual_read}"
                    )


__all__ = [
    "BalAccountAbsentValues",
]
