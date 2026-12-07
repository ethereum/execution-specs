"""Unit tests for BAL modifier functions."""

from typing import Any, Callable

import ethereum_rlp as eth_rlp
import pytest

from execution_testing.base_types import Address
from execution_testing.test_types.block_access_list import (
    BalAccountChange,
    BalBalanceChange,
    BalCodeChange,
    BalNonceChange,
    BalStorageChange,
    BalStorageSlot,
    BlockAccessList,
)
from execution_testing.test_types.block_access_list.modifiers import (
    BalScalarField,
    add_storage_reads,
    append_change,
    append_storage,
    duplicate_account,
    duplicate_balance_change,
    duplicate_code_change,
    duplicate_nonce_change,
    duplicate_slot_change,
    duplicate_storage_read,
    duplicate_storage_slot,
    encode_scalar_non_minimally,
    insert_accounts,
    insert_storage_read,
    modify_balance,
    modify_code,
    modify_nonce,
    modify_storage,
    override_rlp,
    remove_account_strictly,
    remove_nonces,
    reorder_accounts,
    reverse_balance_changes,
    reverse_code_changes,
    reverse_nonce_changes,
    reverse_slot_changes,
    reverse_storage_reads,
    reverse_storage_slots,
    swap_bal_indices,
    swap_last_two_accounts,
)

ALICE = Address(0xA)
CONTRACT = Address(0xC)


@pytest.fixture()
def sample_bal() -> BlockAccessList:
    """Build a minimal BAL with one flat account and one storage account."""
    return BlockAccessList(
        [
            BalAccountChange(
                address=ALICE,
                nonce_changes=[
                    BalNonceChange(block_access_index=1, post_nonce=1),
                ],
                balance_changes=[
                    BalBalanceChange(block_access_index=1, post_balance=100),
                ],
                code_changes=[
                    BalCodeChange(block_access_index=1, new_code=b"\x60"),
                ],
            ),
            BalAccountChange(
                address=CONTRACT,
                storage_changes=[
                    BalStorageSlot(
                        slot=1,
                        slot_changes=[
                            BalStorageChange(
                                block_access_index=1, post_value=0x42
                            ),
                        ],
                    ),
                ],
                storage_reads=[2, 5],
            ),
        ]
    )


def test_duplicate_account(sample_bal: BlockAccessList) -> None:
    """Duplicate an account entry."""
    result = duplicate_account(ALICE)(sample_bal)
    alice_entries = [a for a in result.root if a.address == ALICE]
    assert len(alice_entries) == 2


def test_duplicate_account_missing_raises() -> None:
    """Raise when the target address is absent."""
    bal = BlockAccessList([BalAccountChange(address=ALICE, nonce_changes=[])])
    with pytest.raises(ValueError, match="not found"):
        duplicate_account(CONTRACT)(bal)


def test_duplicate_nonce_change(sample_bal: BlockAccessList) -> None:
    """Duplicate a nonce change by block_access_index."""
    result = duplicate_nonce_change(ALICE, 1)(sample_bal)
    assert len(result.root[0].nonce_changes) == 2
    assert (
        result.root[0].nonce_changes[0].block_access_index
        == result.root[0].nonce_changes[1].block_access_index
    )


def test_duplicate_nonce_change_missing_index_raises(
    sample_bal: BlockAccessList,
) -> None:
    """Raise when the block_access_index is absent."""
    with pytest.raises(ValueError, match="not found"):
        duplicate_nonce_change(ALICE, 99)(sample_bal)


def test_duplicate_balance_change(sample_bal: BlockAccessList) -> None:
    """Duplicate a balance change by block_access_index."""
    result = duplicate_balance_change(ALICE, 1)(sample_bal)
    assert len(result.root[0].balance_changes) == 2


def test_duplicate_balance_change_missing_index_raises(
    sample_bal: BlockAccessList,
) -> None:
    """Raise when the block_access_index is absent."""
    with pytest.raises(ValueError, match="not found"):
        duplicate_balance_change(ALICE, 99)(sample_bal)


# --- duplicate_code_change ---


def test_duplicate_code_change(sample_bal: BlockAccessList) -> None:
    """Duplicate a code change by block_access_index."""
    result = duplicate_code_change(ALICE, 1)(sample_bal)
    assert len(result.root[0].code_changes) == 2
    assert (
        result.root[0].code_changes[0].block_access_index
        == result.root[0].code_changes[1].block_access_index
    )


def test_duplicate_code_change_missing_index_raises(
    sample_bal: BlockAccessList,
) -> None:
    """Raise when the block_access_index is absent."""
    with pytest.raises(ValueError, match="not found"):
        duplicate_code_change(ALICE, 99)(sample_bal)


def test_duplicate_storage_slot(sample_bal: BlockAccessList) -> None:
    """Duplicate a storage slot entry."""
    result = duplicate_storage_slot(CONTRACT, 1)(sample_bal)
    contract = [a for a in result.root if a.address == CONTRACT][0]
    assert len(contract.storage_changes) == 2
    assert contract.storage_changes[0].slot == contract.storage_changes[1].slot


def test_duplicate_storage_slot_missing_raises(
    sample_bal: BlockAccessList,
) -> None:
    """Raise when the slot is absent."""
    with pytest.raises(ValueError, match="not found"):
        duplicate_storage_slot(CONTRACT, 99)(sample_bal)


def test_duplicate_storage_read(sample_bal: BlockAccessList) -> None:
    """Duplicate a storage read entry."""
    result = duplicate_storage_read(CONTRACT, 2)(sample_bal)
    contract = [a for a in result.root if a.address == CONTRACT][0]
    assert len(contract.storage_reads) == 3
    assert contract.storage_reads[0] == contract.storage_reads[1] == 2


def test_duplicate_storage_read_missing_raises(
    sample_bal: BlockAccessList,
) -> None:
    """Raise when the slot is absent from storage_reads."""
    with pytest.raises(ValueError, match="not found"):
        duplicate_storage_read(CONTRACT, 99)(sample_bal)


def test_duplicate_slot_change(sample_bal: BlockAccessList) -> None:
    """Duplicate a slot change within a storage slot."""
    result = duplicate_slot_change(CONTRACT, 1, 1)(sample_bal)
    contract = [a for a in result.root if a.address == CONTRACT][0]
    assert len(contract.storage_changes[0].slot_changes) == 2
    assert (
        contract.storage_changes[0].slot_changes[0].block_access_index
        == contract.storage_changes[0].slot_changes[1].block_access_index
    )


def test_duplicate_slot_change_missing_index_raises(
    sample_bal: BlockAccessList,
) -> None:
    """Raise when the block_access_index is absent within the slot."""
    with pytest.raises(ValueError, match="not found"):
        duplicate_slot_change(CONTRACT, 1, 99)(sample_bal)


def test_duplicate_slot_change_missing_slot_raises(
    sample_bal: BlockAccessList,
) -> None:
    """Raise when the parent slot is absent."""
    with pytest.raises(ValueError, match="not found"):
        duplicate_slot_change(CONTRACT, 99, 1)(sample_bal)


def test_insert_storage_read(sample_bal: BlockAccessList) -> None:
    """Insert a storage read at the correct sorted position."""
    result = insert_storage_read(CONTRACT, 3)(sample_bal)
    contract = [a for a in result.root if a.address == CONTRACT][0]
    assert len(contract.storage_reads) == 3
    assert list(contract.storage_reads) == [2, 3, 5]


def test_insert_storage_read_at_beginning(
    sample_bal: BlockAccessList,
) -> None:
    """Insert before all existing reads."""
    result = insert_storage_read(CONTRACT, 1)(sample_bal)
    contract = [a for a in result.root if a.address == CONTRACT][0]
    assert list(contract.storage_reads) == [1, 2, 5]


def test_insert_storage_read_at_end(sample_bal: BlockAccessList) -> None:
    """Insert after all existing reads."""
    result = insert_storage_read(CONTRACT, 10)(sample_bal)
    contract = [a for a in result.root if a.address == CONTRACT][0]
    assert list(contract.storage_reads) == [2, 5, 10]


def test_insert_storage_read_missing_address_raises() -> None:
    """Raise when the address is absent."""
    bal = BlockAccessList([BalAccountChange(address=ALICE, nonce_changes=[])])
    with pytest.raises(ValueError, match="not found"):
        insert_storage_read(CONTRACT, 1)(bal)


def test_modify_nonce_missing_index_raises(
    sample_bal: BlockAccessList,
) -> None:
    """Raise when the block_access_index is absent from nonce_changes."""
    with pytest.raises(ValueError, match="not found"):
        modify_nonce(ALICE, 99, 42)(sample_bal)


def test_modify_balance_missing_index_raises(
    sample_bal: BlockAccessList,
) -> None:
    """Raise when the block_access_index is absent from balance_changes."""
    with pytest.raises(ValueError, match="not found"):
        modify_balance(ALICE, 99, 9999)(sample_bal)


def test_modify_code_missing_index_raises(sample_bal: BlockAccessList) -> None:
    """Raise when the block_access_index is absent from code_changes."""
    with pytest.raises(ValueError, match="not found"):
        modify_code(ALICE, 99, b"\x00")(sample_bal)


def test_modify_storage_missing_index_raises(
    sample_bal: BlockAccessList,
) -> None:
    """Raise when block_access_index is absent within the storage slot."""
    with pytest.raises(ValueError, match="not found"):
        modify_storage(CONTRACT, 99, 1, 0xFF)(sample_bal)


def test_modify_storage_missing_slot_raises(
    sample_bal: BlockAccessList,
) -> None:
    """Raise when the storage slot itself is absent."""
    with pytest.raises(ValueError, match="not found"):
        modify_storage(CONTRACT, 1, 99, 0xFF)(sample_bal)


def test_modify_nonce_reused_callable_missing_index_still_raises() -> None:
    """Raise even when the same modifier callable is reused across BALs."""
    modifier = modify_nonce(ALICE, 1, 42)
    valid_bal = BlockAccessList(
        [
            BalAccountChange(
                address=ALICE,
                nonce_changes=[
                    BalNonceChange(block_access_index=1, post_nonce=1),
                ],
            )
        ]
    )
    missing_index_bal = BlockAccessList(
        [
            BalAccountChange(
                address=ALICE,
                nonce_changes=[],
            )
        ]
    )

    modifier(valid_bal)

    with pytest.raises(ValueError, match="not found"):
        modifier(missing_index_bal)


def test_reorder_accounts_duplicate_index_raises(
    sample_bal: BlockAccessList,
) -> None:
    """Raise when indices contain duplicates (not a valid permutation)."""
    with pytest.raises(ValueError, match="valid permutation"):
        reorder_accounts([0, 0])(sample_bal)


def test_reorder_accounts_out_of_range_raises(
    sample_bal: BlockAccessList,
) -> None:
    """Raise when indices are not a valid permutation (skipped index)."""
    with pytest.raises(ValueError, match="valid permutation"):
        reorder_accounts([0, 2])(sample_bal)


_EMPTY_BAL = BlockAccessList([])
_ALICE_ONLY_BAL = BlockAccessList(
    [BalAccountChange(address=ALICE, nonce_changes=[])]
)


@pytest.mark.parametrize(
    "modifier_factory, missing_bal",
    [
        pytest.param(
            lambda: remove_nonces(ALICE), _EMPTY_BAL, id="remove_nonces"
        ),
        pytest.param(
            lambda: swap_bal_indices(1, 1), _EMPTY_BAL, id="swap_bal_indices"
        ),
        pytest.param(
            lambda: append_change(
                ALICE, BalNonceChange(block_access_index=2, post_nonce=5)
            ),
            _EMPTY_BAL,
            id="append_change",
        ),
        pytest.param(
            lambda: append_storage(CONTRACT, slot=7, read=True),
            _EMPTY_BAL,
            id="append_storage",
        ),
        pytest.param(
            lambda: duplicate_account(ALICE),
            _EMPTY_BAL,
            id="duplicate_account",
        ),
        pytest.param(
            lambda: duplicate_nonce_change(ALICE, 1),
            _ALICE_ONLY_BAL,
            id="duplicate_nonce_change",
        ),
        pytest.param(
            lambda: insert_storage_read(CONTRACT, 99),
            _EMPTY_BAL,
            id="insert_storage_read",
        ),
    ],
)
def test_reused_callable_does_not_carry_found_state(
    sample_bal: BlockAccessList,
    modifier_factory: Callable[
        [], Callable[[BlockAccessList], BlockAccessList]
    ],
    missing_bal: BlockAccessList,
) -> None:
    """A modifier's found-state must not persist across calls."""
    modifier = modifier_factory()
    modifier(sample_bal)
    with pytest.raises(ValueError, match="not found"):
        modifier(missing_bal)


@pytest.mark.parametrize(
    "field, address, leaf_path, canonical_leaf",
    [
        pytest.param(
            "storage_slot", CONTRACT, (1, 1, 0, 0), b"\x01", id="storage_slot"
        ),
        pytest.param(
            "storage_value",
            CONTRACT,
            (1, 1, 0, 1, 0, 1),
            b"\x42",
            id="storage_value",
        ),
        pytest.param(
            "storage_read", CONTRACT, (1, 2, 0), b"\x02", id="storage_read"
        ),
        pytest.param("balance", ALICE, (0, 3, 0, 1), b"\x64", id="balance"),
        pytest.param(
            "block_access_index",
            ALICE,
            (0, 3, 0, 0),
            b"\x01",
            id="block_access_index",
        ),
        pytest.param("nonce", ALICE, (0, 4, 0, 1), b"\x01", id="nonce"),
        pytest.param(
            "nonce_block_access_index",
            ALICE,
            (0, 4, 0, 0),
            b"\x01",
            id="nonce_block_access_index",
        ),
    ],
)
def test_encode_scalar_non_minimally(
    sample_bal: BlockAccessList,
    field: BalScalarField,
    address: Address,
    leaf_path: tuple[int, ...],
    canonical_leaf: bytes,
) -> None:
    """Only the targeted leaf changes, and only in its encoding."""
    encoded = encode_scalar_non_minimally(address, field)(sample_bal)

    assert encoded != sample_bal.rlp
    assert BlockAccessList.from_rlp(encoded).rlp == sample_bal.rlp

    leaf: Any = eth_rlp.decode(encoded)
    for index in leaf_path:
        leaf = leaf[index]
    assert leaf == b"\x00" + canonical_leaf


@pytest.mark.parametrize(
    "field",
    [
        "storage_slot",
        "storage_value",
        "storage_read",
        "balance",
        "block_access_index",
        "nonce",
        "nonce_block_access_index",
    ],
)
def test_encode_scalar_non_minimally_missing_entry_raises(
    field: BalScalarField,
) -> None:
    """Raise when the account has no entry for the targeted field."""
    with pytest.raises(ValueError, match=f"No {field} entry"):
        encode_scalar_non_minimally(ALICE, field)(_ALICE_ONLY_BAL)


def test_encode_scalar_non_minimally_missing_address_raises() -> None:
    """Raise when the address is absent."""
    with pytest.raises(ValueError, match="not found"):
        encode_scalar_non_minimally(ALICE, "balance")(_EMPTY_BAL)


def test_encode_scalar_non_minimally_unknown_field_raises(
    sample_bal: BlockAccessList,
) -> None:
    """Raise when the field is not a BAL scalar."""
    unknown_field: Any = "code"
    with pytest.raises(ValueError, match="Unknown BAL scalar field"):
        encode_scalar_non_minimally(ALICE, unknown_field)(sample_bal)


def test_override_rlp_commits_encoder_output(
    sample_bal: BlockAccessList,
) -> None:
    """`override_rlp` makes the encoder's bytes the BAL's serialization."""
    encoder = encode_scalar_non_minimally(ALICE, "balance")
    overridden = override_rlp(encoder)(sample_bal)

    assert overridden.rlp == encoder(sample_bal)
    assert overridden.rlp != sample_bal.rlp
    assert overridden.root == sample_bal.root


@pytest.fixture()
def two_entry_bal() -> BlockAccessList:
    """Build a BAL whose every list on ALICE holds two entries in order."""
    return BlockAccessList(
        [
            BalAccountChange(
                address=ALICE,
                nonce_changes=[
                    BalNonceChange(block_access_index=1, post_nonce=1),
                    BalNonceChange(block_access_index=2, post_nonce=2),
                ],
                balance_changes=[
                    BalBalanceChange(block_access_index=1, post_balance=100),
                    BalBalanceChange(block_access_index=2, post_balance=90),
                ],
                code_changes=[
                    BalCodeChange(block_access_index=1, new_code=b"\x60"),
                    BalCodeChange(block_access_index=2, new_code=b"\x61"),
                ],
                storage_changes=[
                    BalStorageSlot(
                        slot=1,
                        slot_changes=[
                            BalStorageChange(
                                block_access_index=1, post_value=0x42
                            ),
                            BalStorageChange(
                                block_access_index=2, post_value=0x43
                            ),
                        ],
                    ),
                    BalStorageSlot(
                        slot=2,
                        slot_changes=[
                            BalStorageChange(
                                block_access_index=1, post_value=0x44
                            ),
                        ],
                    ),
                ],
                storage_reads=[3, 4],
            ),
        ]
    )


ACCOUNT_LISTS = (
    "storage_changes",
    "storage_reads",
    "balance_changes",
    "nonce_changes",
    "code_changes",
)


def _alice(bal: BlockAccessList) -> BalAccountChange:
    return [a for a in bal.root if a.address == ALICE][0]


@pytest.mark.parametrize(
    "modifier, field",
    [
        pytest.param(
            reverse_storage_slots(ALICE), "storage_changes", id="storage_slots"
        ),
        pytest.param(
            reverse_storage_reads(ALICE), "storage_reads", id="storage_reads"
        ),
        pytest.param(
            reverse_balance_changes(ALICE),
            "balance_changes",
            id="balance_changes",
        ),
        pytest.param(
            reverse_nonce_changes(ALICE), "nonce_changes", id="nonce_changes"
        ),
        pytest.param(
            reverse_code_changes(ALICE), "code_changes", id="code_changes"
        ),
    ],
)
def test_reverse_account_field(
    two_entry_bal: BlockAccessList,
    modifier: Callable[[BlockAccessList], BlockAccessList],
    field: str,
) -> None:
    """Reverse one list of the account and leave the others untouched."""
    before = _alice(two_entry_bal)
    after = _alice(modifier(two_entry_bal))
    assert getattr(after, field) == list(reversed(getattr(before, field)))
    for other in ACCOUNT_LISTS:
        if other != field:
            assert getattr(after, other) == getattr(before, other)


def test_reverse_slot_changes(two_entry_bal: BlockAccessList) -> None:
    """Reverse the change list of one slot only."""
    result = reverse_slot_changes(ALICE, 1)(two_entry_bal)
    slots = _alice(result).storage_changes
    assert [c.block_access_index for c in slots[0].slot_changes] == [2, 1]
    assert slots[1] == _alice(two_entry_bal).storage_changes[1]


def test_reverse_single_entry_raises(sample_bal: BlockAccessList) -> None:
    """Raise instead of silently leaving a one-entry list unchanged."""
    with pytest.raises(ValueError, match="at least two"):
        reverse_nonce_changes(ALICE)(sample_bal)


def test_reverse_slot_changes_single_change_raises(
    two_entry_bal: BlockAccessList,
) -> None:
    """Raise instead of silently leaving a one-change slot unchanged."""
    with pytest.raises(ValueError, match="at least two"):
        reverse_slot_changes(ALICE, 2)(two_entry_bal)


def test_reverse_missing_address_raises(sample_bal: BlockAccessList) -> None:
    """Raise when the address is absent."""
    with pytest.raises(ValueError, match="not found"):
        reverse_storage_reads(Address(0xB))(sample_bal)


def test_reverse_slot_changes_missing_slot_raises(
    two_entry_bal: BlockAccessList,
) -> None:
    """Raise when the slot is absent."""
    with pytest.raises(ValueError, match="not found"):
        reverse_slot_changes(ALICE, 99)(two_entry_bal)


def test_remove_account_strictly(sample_bal: BlockAccessList) -> None:
    """Remove the named account."""
    result = remove_account_strictly(ALICE)(sample_bal)
    assert [a.address for a in result.root] == [CONTRACT]


def test_remove_account_strictly_missing_raises(
    sample_bal: BlockAccessList,
) -> None:
    """Raise instead of silently leaving the list unchanged."""
    with pytest.raises(ValueError, match="not found"):
        remove_account_strictly(Address(0xB))(sample_bal)


def test_insert_accounts_keeps_sorted(sample_bal: BlockAccessList) -> None:
    """Insert between existing accounts without breaking the sort."""
    inserted = BalAccountChange(address=Address(0xB))
    result = insert_accounts([inserted])(sample_bal)
    assert [a.address for a in result.root] == [ALICE, Address(0xB), CONTRACT]


def test_swap_last_two_accounts() -> None:
    """Swap only the final pair of accounts."""
    bal = BlockAccessList(
        [BalAccountChange(address=Address(i)) for i in (1, 2, 3)]
    )
    result = swap_last_two_accounts()(bal)
    assert [a.address for a in result.root] == [
        Address(1),
        Address(3),
        Address(2),
    ]


def test_add_storage_reads(sample_bal: BlockAccessList) -> None:
    """Add reads only to accounts that touch no storage."""
    result = add_storage_reads(2)(sample_bal)
    alice, contract = result.root
    assert list(alice.storage_reads) == [0, 1]
    assert list(contract.storage_reads) == [2, 5]
    assert list(sample_bal.root[0].storage_reads) == []
    # Storage that is only changed, or only read, also skips the account.
    storage = sample_bal.root[1]
    for account in (
        storage.model_copy(update={"storage_reads": []}),
        storage.model_copy(update={"storage_changes": []}),
    ):
        result = add_storage_reads(2)(BlockAccessList([account]))
        assert result.root[0].storage_reads == account.storage_reads
