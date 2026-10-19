"""
Block Access List expectation classes for test validation.

This module contains classes for defining and validating expected
BAL values in tests.
"""

from typing import Any, Callable, ClassVar, Dict, List, Optional

from pydantic import Field, PrivateAttr

from execution_testing.base_types import (
    Address,
    Bytes,
    CamelModel,
    StorageKey,
)

from .account_absent_values import BalAccountAbsentValues
from .account_changes import (
    BalAccountChange,
    BalBalanceChange,
    BalCodeChange,
    BalNonceChange,
    BalStorageSlot,
    remap_change_indices,
)
from .exceptions import BlockAccessListValidationError
from .t8n import BlockAccessList


class BalAccountExpectation(CamelModel):
    """
    Represents expected changes to a specific account in a block.

    Same as BalAccountChange but without the address field,
    used for expectations.
    """

    nonce_changes: List[BalNonceChange] = Field(
        default_factory=list, description="List of expected nonce changes"
    )
    balance_changes: List[BalBalanceChange] = Field(
        default_factory=list, description="List of expected balance changes"
    )
    code_changes: List[BalCodeChange] = Field(
        default_factory=list, description="List of expected code changes"
    )
    storage_changes: List[BalStorageSlot] = Field(
        default_factory=list, description="List of expected storage changes"
    )
    storage_reads: List[StorageKey] = Field(
        default_factory=list, description="List of expected read storage slots"
    )
    absent_values: Optional[BalAccountAbsentValues] = Field(
        default=None,
        description=(
            "Explicit absent value expectations using BalAccountAbsentValues"
        ),
    )

    _EMPTY: ClassVar[Optional["BalAccountExpectation"]] = None

    @classmethod
    def empty(cls) -> "BalAccountExpectation":
        """
        Create an expectation that validates the account has NO changes.

        This is distinct from `BalAccountExpectation()` with no fields set,
        which is ambiguous and clashes with `model_fields_set` logic, and
        will raise a clarifying error if used in expectations.

        Returns:
            A BalAccountExpectation instance with all change lists empty.
            This uses a classvar to facilitate identity checks across
            multiple expectation instances.

        """
        if cls._EMPTY is None:
            cls._EMPTY = cls(
                nonce_changes=[],
                balance_changes=[],
                code_changes=[],
                storage_changes=[],
                storage_reads=[],
            )
        return cls._EMPTY

    def with_remapped_indices(
        self, remap: Callable[[int], int]
    ) -> "BalAccountExpectation":
        """
        Return this expectation with its block access indices remapped.

        Which fields the expectation set is kept, since only those are
        verified, and `empty()` is returned as is so that it stays
        recognizable by identity.
        """
        if self is BalAccountExpectation.empty():
            return self

        update: Dict[str, Any] = {}
        for name in ("nonce_changes", "balance_changes", "code_changes"):
            if name in self.model_fields_set:
                update[name] = remap_change_indices(getattr(self, name), remap)
        if "storage_changes" in self.model_fields_set:
            update["storage_changes"] = [
                slot.with_remapped_indices(remap)
                for slot in self.storage_changes
            ]
        absent = self.absent_values
        if absent is not None:
            update["absent_values"] = absent.with_remapped_indices(remap)
        return self.model_copy(update=update)


def compose(
    *modifiers: Callable[["BlockAccessList"], "BlockAccessList"],
) -> Callable[["BlockAccessList"], "BlockAccessList"]:
    """Compose multiple modifiers into a single modifier."""

    def composed(bal: BlockAccessList) -> BlockAccessList:
        result = bal
        for modifier in modifiers:
            result = modifier(result)
        return result

    return composed


class BlockAccessListExpectation(CamelModel):
    """
    Block Access List expectation model for test writing.

    This model is used to define expected BAL values in tests. It supports:
    - Partial validation (only checks explicitly set fields)
    - Convenient test syntax with named parameters
    - Verification against actual BAL from t8n
    - Explicit exclusion of addresses (using None values)

    Example:
        # In test definition
        expected_block_access_list = BlockAccessListExpectation(
            account_expectations={
                alice: BalAccountExpectation(
                    nonce_changes=[
                        BalNonceChange(block_access_index=1, post_nonce=1)
                    ]
                ),
                bob: None,  # Bob should NOT be in the BAL
            }
        )

    """

    account_expectations: Dict[Address, BalAccountExpectation | None] = Field(
        default_factory=dict,
        description="Expected account changes or exclusions to verify",
    )

    _modifier: Callable[["BlockAccessList"], "BlockAccessList"] | None = (
        PrivateAttr(default=None)
    )
    _rlp_modifier: Callable[["BlockAccessList"], Bytes] | None = PrivateAttr(
        default=None
    )

    def modify(
        self, *modifiers: Callable[["BlockAccessList"], "BlockAccessList"]
    ) -> "BlockAccessListExpectation":
        """
        Create a new expectation with a modifier for invalid test cases.

        Args:
            modifiers: One or more functions that take and return
                       a BlockAccessList

        Returns:
            A new BlockAccessListExpectation instance with
            the modifiers applied

        Example:
            from execution_testing.test_types.block_access_list.
            modifiers import remove_nonces

            expectation = BlockAccessListExpectation(
                account_expectations={...}
            ).modify(remove_nonces(alice))

        """
        if self._modifier is not None:
            raise ValueError(
                "This expectation already has a content modifier; a second "
                "`modify` call would replace it. Pass every modifier to a "
                "single `modify` call instead."
            )
        new_instance = self.model_copy(deep=True)
        new_instance._modifier = compose(*modifiers)
        return new_instance

    def modify_if_invalid_test(
        self, t8n_bal: "BlockAccessList"
    ) -> "BlockAccessList":
        """
        Apply the modifier to the given BAL if this is an invalid test case.

        Args:
            t8n_bal: The BlockAccessList from t8n tool

        Returns:
            The potentially transformed BlockAccessList for the fixture

        """
        if self._modifier is None:
            return t8n_bal
        modified = self._modifier(t8n_bal)
        if not isinstance(modified, BlockAccessList):
            raise TypeError(
                "`modify` expects a content modifier returning a "
                f"BlockAccessList, got {type(modified).__name__}. Use "
                "`modify_rlp` or `override_rlp` for encoders."
            )
        return modified

    def modify_rlp(
        self, modifier: Callable[["BlockAccessList"], Bytes]
    ) -> "BlockAccessListExpectation":
        """
        Create a new expectation that re-encodes the BAL carried by the
        engine payload, leaving the header commitment canonical.

        Use this for encoding-level invalid cases; `modify` changes the
        BAL's contents and so also moves the header hash.

        Only the engine payload can carry the re-encoding, so the test must
        be marked `blockchain_test_engine_only`.
        """
        if self._rlp_modifier is not None:
            raise ValueError(
                "This expectation already re-encodes the block access list; "
                "a second `modify_rlp` call would replace the first. Keep a "
                "single `modify_rlp` call."
            )
        new_instance = self.model_copy(deep=True)
        new_instance._rlp_modifier = modifier
        return new_instance

    def modified_rlp(self, bal: "BlockAccessList") -> Bytes | None:
        """Return the re-encoded payload BAL, or None if unmodified."""
        if self._rlp_modifier is None:
            return None
        encoded = self._rlp_modifier(bal)
        if not isinstance(encoded, bytes):
            raise TypeError(
                "`modify_rlp` expects an encoder returning bytes, got "
                f"{type(encoded).__name__}. Use `modify` for content "
                "modifiers."
            )
        return Bytes(encoded)

    @property
    def has_modifier(self) -> bool:
        """Return whether this expectation rewrites the BAL."""
        return self._modifier is not None or self._rlp_modifier is not None

    @property
    def has_rlp_modifier(self) -> bool:
        """Return whether this expectation re-encodes the payload BAL."""
        return self._rlp_modifier is not None

    def with_remapped_indices(
        self, remap: Callable[[int], int]
    ) -> "BlockAccessListExpectation":
        """
        Return an expectation with every block access index replaced by
        `remap(index)`.

        A test pins the index its transaction takes in a block of its own.
        The same transaction sent to a live network takes whichever index
        the block it is packed into gives it, so the expected indices have
        to move with it.
        """
        return self.model_copy(
            update={
                "account_expectations": {
                    address: (
                        expectation.with_remapped_indices(remap)
                        if expectation is not None
                        else None
                    )
                    for address, expectation in (
                        self.account_expectations.items()
                    )
                }
            }
        )

    def verify_against(self, actual_bal: "BlockAccessList") -> None:
        """
        Verify that the actual BAL from the client matches this expected BAL.

        Validation steps:
        1. Verify address expectations - presence or explicit absence
        2. Verify expected changes within accounts match actual changes

        Args:
            actual_bal: The BlockAccessList model from the client

        Raises:
            BlockAccessListValidationError: If verification fails

        """
        actual_accounts_by_addr = {acc.address: acc for acc in actual_bal.root}
        for address, expectation in self.account_expectations.items():
            if expectation is None:
                # check explicit exclusion of address when set to `None`
                if address in actual_accounts_by_addr:
                    raise BlockAccessListValidationError(
                        f"Address {address} should not be in BAL but was found"
                    )
            elif not expectation.model_fields_set:
                # Disallow ambiguous BalAccountExpectation() with no fields set
                raise BlockAccessListValidationError(
                    f"Address {address}: BalAccountExpectation() with no "
                    "fields set is ambiguous. Use BalAccountExpectation."
                    "empty() to validate no changes, or explicitly set the "
                    "fields to validate (e.g., nonce_changes=[...])."
                )
            else:
                # check address is present and validate changes
                if address not in actual_accounts_by_addr:
                    raise BlockAccessListValidationError(
                        f"Expected address {address} not found in actual BAL"
                    )

                if expectation is BalAccountExpectation.empty():
                    # explicit check for "no changes" validation w/ .empty()
                    if actual_accounts_by_addr.get(
                        address
                    ) != BalAccountChange(address=address):
                        raise BlockAccessListValidationError(
                            f"No account changes expected for {address} but "
                            f"found changes: "
                            f"{actual_accounts_by_addr[address]}"
                        )

                actual_account = actual_accounts_by_addr[address]
                try:
                    self._compare_account_expectations(
                        expectation, actual_account
                    )
                except AssertionError as e:
                    raise BlockAccessListValidationError(
                        f"Account {address}: {str(e)}"
                    ) from e

    @staticmethod
    def _compare_account_expectations(
        expected: BalAccountExpectation, actual: BalAccountChange
    ) -> None:
        """
        Compare expected and actual account changes using
        subsequence validation.

        Args:
            expected: The expected account changes
            actual: The actual account changes from the BAL

        Raises:
            AssertionError: If validation fails

        """
        # Check absence expectations first if defined
        if expected.absent_values is not None:
            expected.absent_values.validate_against(actual)

        # Validate expected changes using subsequence validation
        field_pairs: List[tuple[str, Any, Any]] = [
            ("nonce_changes", expected.nonce_changes, actual.nonce_changes),
            (
                "balance_changes",
                expected.balance_changes,
                actual.balance_changes,
            ),
            ("code_changes", expected.code_changes, actual.code_changes),
            (
                "storage_changes",
                expected.storage_changes,
                actual.storage_changes,
            ),
            ("storage_reads", expected.storage_reads, actual.storage_reads),
        ]

        for field_name, expected_list, actual_list in field_pairs:
            # Only validate fields that were explicitly set
            if field_name not in expected.model_fields_set:
                continue

            # Check if explicitly set to empty but actual has values
            if not expected_list and actual_list:
                raise BlockAccessListValidationError(
                    f"Expected {field_name} to be empty but found "
                    f"{actual_list}"
                )

            if field_name == "storage_reads":
                # storage_reads is a simple list of StorageKey
                actual_idx = 0
                for expected_read in expected_list:
                    found = False
                    while actual_idx < len(actual_list):
                        if actual_list[actual_idx] == expected_read:
                            found = True
                            actual_idx += 1
                            break
                        actual_idx += 1

                    if not found:
                        raise BlockAccessListValidationError(
                            f"Storage read {expected_read} not found or not "
                            f"in correct order. Actual reads: {actual_list}"
                        )

            elif field_name == "storage_changes":
                # storage_changes is a list of BalStorageSlot
                actual_idx = 0
                for expected_slot in expected_list:
                    found = False
                    while actual_idx < len(actual_list):
                        if actual_list[actual_idx].slot == expected_slot.slot:
                            # Found matching slot, now validate slot_changes
                            actual_slot_changes = actual_list[
                                actual_idx
                            ].slot_changes
                            expected_slot_changes = expected_slot.slot_changes

                            if expected_slot.validate_any_change:
                                # Assert at least one change exists
                                if not actual_slot_changes:
                                    raise BlockAccessListValidationError(
                                        f"Expected at least one change "
                                        f"in slot {expected_slot.slot} "
                                        f"(validate_any_change=True) "
                                        f"but found none"
                                    )
                            elif not expected_slot_changes:
                                # Explicitly empty = assert no changes
                                if actual_slot_changes:
                                    raise BlockAccessListValidationError(
                                        f"Expected no changes in slot "
                                        f"{expected_slot.slot} but found "
                                        f"{actual_slot_changes}"
                                    )
                            else:
                                # Validate slot_changes as subsequence
                                slot_actual_idx = 0
                                for expected_change in expected_slot_changes:
                                    slot_found = False
                                    while slot_actual_idx < len(
                                        actual_slot_changes
                                    ):
                                        actual_change = actual_slot_changes[
                                            slot_actual_idx
                                        ]
                                        actual_ba_idx = (
                                            actual_change.block_access_index
                                        )
                                        expected_ba_idx = (
                                            expected_change.block_access_index
                                        )
                                        idx_match = (
                                            actual_ba_idx == expected_ba_idx
                                        )
                                        val_match = (
                                            actual_change.post_value
                                            == expected_change.post_value
                                        )
                                        if idx_match and val_match:
                                            slot_found = True
                                            slot_actual_idx += 1
                                            break
                                        slot_actual_idx += 1

                                    if not slot_found:
                                        raise BlockAccessListValidationError(
                                            f"Storage change "
                                            f"{expected_change} not found or "
                                            f"not in correct order in slot "
                                            f"{expected_slot.slot}. Actual "
                                            f"slot changes: "
                                            f"{actual_slot_changes}"
                                        )

                            found = True
                            actual_idx += 1
                            break
                        actual_idx += 1

                    if not found:
                        raise BlockAccessListValidationError(
                            f"Storage slot {expected_slot.slot} not found "
                            f"or not in correct order. Actual slots: "
                            f"{[s.slot for s in actual_list]}"
                        )

            else:
                # Handle nonce_changes, balance_changes, code_changes
                # Create tuples for comparison (ordering already validated)
                expected_tuples: List[tuple[Any, ...]]
                actual_tuples: List[tuple[Any, ...]]
                if field_name == "nonce_changes":
                    expected_tuples = [
                        (c.block_access_index, c.post_nonce)
                        for c in expected_list
                    ]
                    actual_tuples = [
                        (c.block_access_index, c.post_nonce)
                        for c in actual_list
                    ]
                    item_type = "nonce"
                elif field_name == "balance_changes":
                    expected_tuples = [
                        (c.block_access_index, int(c.post_balance))
                        for c in expected_list
                    ]
                    actual_tuples = [
                        (c.block_access_index, int(c.post_balance))
                        for c in actual_list
                    ]
                    item_type = "balance"
                elif field_name == "code_changes":
                    expected_tuples = [
                        (c.block_access_index, c.new_code, c.new_code_hash)
                        for c in expected_list
                    ]
                    actual_tuples = [
                        (c.block_access_index, c.new_code, c.new_code_hash)
                        for c in actual_list
                    ]
                    item_type = "code"
                else:
                    # sanity check
                    raise ValueError(f"Unexpected field type: {field_name}")

                # Check that expected forms a subsequence of actual
                actual_idx = 0
                for exp_tuple in expected_tuples:
                    found = False
                    while actual_idx < len(actual_tuples):
                        if actual_tuples[actual_idx] == exp_tuple:
                            found = True
                            actual_idx += 1
                            break
                        actual_idx += 1

                    if not found:
                        raise BlockAccessListValidationError(
                            f"{item_type.capitalize()} change {exp_tuple} not "
                            f"found or not in correct order. Actual changes: "
                            f"{actual_tuples}"
                        )


__all__ = [
    "BalAccountExpectation",
    "BlockAccessListExpectation",
    "compose",
]
