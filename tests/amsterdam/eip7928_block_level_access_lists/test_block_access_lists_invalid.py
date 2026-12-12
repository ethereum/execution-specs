"""
Test cases for invalid Block Access Lists.

These tests verify that clients properly reject blocks with corrupted BALs.
"""

from typing import Callable, Sequence, Type

import pytest
from execution_testing import (
    Account,
    Address,
    Alloc,
    AuthorizationTuple,
    BalAccountChange,
    BalAccountExpectation,
    BalBalanceChange,
    BalCodeChange,
    BalNonceChange,
    BalStorageChange,
    BalStorageSlot,
    Block,
    BlockAccessList,
    BlockAccessListExpectation,
    BlockchainTestFiller,
    BlockException,
    Bytes,
    EIPChecklist,
    Environment,
    FeeSystemContractRequest,
    Fork,
    Hash,
    Header,
    Initcode,
    Op,
    RecipientType,
    Storage,
    Transaction,
    Withdrawal,
    compute_create_address,
)
from execution_testing.test_types.block_access_list.modifiers import (
    BalScalarField,
    append_account,
    append_change,
    append_empty_slot,
    append_storage,
    duplicate_account,
    duplicate_balance_change,
    duplicate_code_change,
    duplicate_nonce_change,
    duplicate_slot_change,
    duplicate_storage_read,
    duplicate_storage_slot,
    encode_scalar_non_minimally,
    insert_storage_read,
    modify_balance,
    modify_code,
    modify_nonce,
    modify_storage,
    override_rlp,
    remove_accounts,
    remove_balances,
    remove_code,
    remove_nonces,
    remove_slot_change,
    remove_storage,
    remove_storage_reads,
    reverse_accounts,
    reverse_balance_changes,
    reverse_code_changes,
    reverse_nonce_changes,
    reverse_slot_changes,
    reverse_storage_reads,
    reverse_storage_slots,
    sort_accounts_by_address,
    swap_bal_indices,
)

from ...prague.eip7702_set_code_tx.spec import Spec as Spec7702
from .spec import ref_spec_7928
from .test_block_access_lists_eip2935 import (
    HISTORY_STORAGE_ADDRESS,
    block_hash_system_call_expectations,
)
from .test_block_access_lists_eip4788 import (
    BEACON_ROOTS_ADDRESS,
    SYSTEM_ADDRESS,
    beacon_root_system_call_expectations,
    get_beacon_root_slots,
)

REFERENCE_SPEC_GIT_PATH = ref_spec_7928.git_path
REFERENCE_SPEC_VERSION = ref_spec_7928.version


def pad_with_untouched_accounts(
    addresses: Sequence[Address], item_count: int
) -> Callable[[BlockAccessList], BlockAccessList]:
    """
    Append accounts with no changes until the list holds `item_count`
    items: one per address plus one per unique storage key.
    """

    def transform(bal: BlockAccessList) -> BlockAccessList:
        items = sum(
            1
            + len(
                {int(slot.slot) for slot in account.storage_changes}
                | {int(slot) for slot in account.storage_reads}
            )
            for account in bal.root
        )
        missing = item_count - items
        assert 0 < missing <= len(addresses), missing
        padding = [BalAccountChange(address=a) for a in addresses[:missing]]
        return BlockAccessList(root=[*bal.root, *padding])

    return transform


@pytest.mark.valid_from("Amsterdam")
@pytest.mark.exception_test
def test_bal_invalid_missing_nonce(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
) -> None:
    """
    Test that clients reject blocks where BAL is missing required nonce
    changes.
    """
    sender = pre.fund_eoa(amount=10**18)
    receiver = pre.fund_eoa(amount=0)

    tx = Transaction(
        sender=sender,
        to=receiver,
        value=10**15,
    )

    blockchain_test(
        pre=pre,
        post={
            sender: Account(balance=10**18, nonce=0),
            receiver: None,
        },
        blocks=[
            Block(
                txs=[tx],
                exception=BlockException.INVALID_BLOCK_ACCESS_LIST,
                expected_block_access_list=BlockAccessListExpectation(
                    account_expectations={
                        sender: BalAccountExpectation(
                            nonce_changes=[
                                BalNonceChange(
                                    block_access_index=1, post_nonce=1
                                )
                            ],
                        ),
                    }
                ).modify(remove_nonces(sender)),
            )
        ],
    )


@pytest.mark.valid_from("Amsterdam")
@pytest.mark.exception_test
def test_bal_invalid_nonce_value(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
) -> None:
    """
    Test that clients reject blocks where BAL contains incorrect nonce value.
    """
    sender = pre.fund_eoa(amount=10**18)
    receiver = pre.fund_eoa(amount=0)

    tx = Transaction(
        sender=sender,
        to=receiver,
        value=10**15,
    )

    blockchain_test(
        pre=pre,
        post={
            sender: Account(balance=10**18, nonce=0),  # Unchanged
            receiver: None,
        },
        blocks=[
            Block(
                txs=[tx],
                exception=BlockException.INVALID_BLOCK_ACCESS_LIST,
                expected_block_access_list=BlockAccessListExpectation(
                    account_expectations={
                        sender: BalAccountExpectation(
                            nonce_changes=[
                                BalNonceChange(
                                    block_access_index=1, post_nonce=1
                                )
                            ],
                        ),
                    }
                ).modify(modify_nonce(sender, block_access_index=1, nonce=42)),
            )
        ],
    )


@pytest.mark.valid_from("Amsterdam")
@pytest.mark.exception_test
def test_bal_invalid_storage_value(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
) -> None:
    """
    Test that clients reject blocks where BAL contains incorrect storage
    values.
    """
    sender = pre.fund_eoa(amount=10**18)

    # Simple storage contract with canary values
    storage = Storage({1: 0, 2: 0, 3: 0})  # type: ignore
    contract = pre.deploy_contract(
        code=Op.SSTORE(1, 1) + Op.SSTORE(2, 2) + Op.SSTORE(3, 3),
        storage=storage.canary(),
    )

    tx = Transaction(sender=sender, to=contract)

    blockchain_test(
        pre=pre,
        post={
            sender: Account(balance=10**18, nonce=0),
            contract: Account(storage=storage.canary()),
        },
        blocks=[
            Block(
                txs=[tx],
                exception=BlockException.INVALID_BLOCK_ACCESS_LIST,
                expected_block_access_list=BlockAccessListExpectation(
                    account_expectations={
                        contract: BalAccountExpectation(
                            storage_changes=[
                                BalStorageSlot(
                                    slot=0x01,
                                    slot_changes=[
                                        BalStorageChange(
                                            block_access_index=1,
                                            post_value=0x01,
                                        )
                                    ],
                                ),
                                BalStorageSlot(
                                    slot=0x02,
                                    slot_changes=[
                                        BalStorageChange(
                                            block_access_index=1,
                                            post_value=0x02,
                                        )
                                    ],
                                ),
                                BalStorageSlot(
                                    slot=0x03,
                                    slot_changes=[
                                        BalStorageChange(
                                            block_access_index=1,
                                            post_value=0x03,
                                        )
                                    ],
                                ),
                            ],
                        ),
                    }
                ).modify(
                    # Corrupt storage value for slot 0x02
                    modify_storage(
                        contract, block_access_index=1, slot=0x02, value=0xFF
                    )
                ),
            )
        ],
    )


@pytest.mark.valid_from("Amsterdam")
@pytest.mark.exception_test
def test_bal_invalid_tx_order(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
) -> None:
    """
    Test that clients reject blocks where BAL has incorrect transaction
    ordering.
    """
    sender1 = pre.fund_eoa(amount=10**18)
    sender2 = pre.fund_eoa(amount=10**18)
    receiver = pre.fund_eoa(amount=0)

    tx1 = Transaction(
        sender=sender1,
        to=receiver,
        value=10**15,
    )

    tx2 = Transaction(
        sender=sender2,
        to=receiver,
        value=2 * 10**15,
    )

    blockchain_test(
        pre=pre,
        post={
            sender1: Account(balance=10**18, nonce=0),
            sender2: Account(balance=10**18, nonce=0),
            receiver: None,
        },
        blocks=[
            Block(
                txs=[tx1, tx2],
                exception=BlockException.INVALID_BLOCK_ACCESS_LIST,
                expected_block_access_list=BlockAccessListExpectation(
                    account_expectations={
                        sender1: BalAccountExpectation(
                            nonce_changes=[
                                BalNonceChange(
                                    block_access_index=1, post_nonce=1
                                )
                            ],
                        ),
                        sender2: BalAccountExpectation(
                            nonce_changes=[
                                BalNonceChange(
                                    block_access_index=2, post_nonce=1
                                )
                            ],
                        ),
                        receiver: BalAccountExpectation(
                            balance_changes=[
                                BalBalanceChange(
                                    block_access_index=1, post_balance=10**15
                                ),
                                BalBalanceChange(
                                    block_access_index=2,
                                    post_balance=3 * 10**15,
                                ),
                            ],
                        ),
                    }
                ).modify(swap_bal_indices(1, 2)),
            )
        ],
    )


@pytest.mark.valid_from("Amsterdam")
@pytest.mark.exception_test
def test_bal_invalid_account(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
) -> None:
    """
    Test that clients reject blocks where BAL contains accounts that don't
    exist.
    """
    sender = pre.fund_eoa(amount=10**18)
    receiver = pre.fund_eoa(amount=0)
    phantom = pre.fund_eoa(amount=0)

    tx = Transaction(
        sender=sender,
        to=receiver,
        value=10**15,
    )

    blockchain_test(
        pre=pre,
        post={
            sender: Account(balance=10**18, nonce=0),
            receiver: None,
            phantom: None,
        },
        blocks=[
            Block(
                txs=[tx],
                exception=BlockException.INVALID_BLOCK_ACCESS_LIST,
                expected_block_access_list=BlockAccessListExpectation(
                    account_expectations={
                        sender: BalAccountExpectation(
                            nonce_changes=[
                                BalNonceChange(
                                    block_access_index=1, post_nonce=1
                                )
                            ],
                        ),
                    }
                ).modify(
                    append_account(
                        BalAccountChange(
                            address=phantom,
                            nonce_changes=[
                                BalNonceChange(
                                    block_access_index=1, post_nonce=1
                                )
                            ],
                        )
                    )
                ),
            )
        ],
    )


@pytest.mark.valid_from("Amsterdam")
@pytest.mark.exception_test
def test_bal_invalid_duplicate_account(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
) -> None:
    """
    Test that clients reject blocks where BAL contains duplicate account
    entries.
    """
    sender = pre.fund_eoa(amount=10**18)
    receiver = pre.fund_eoa(amount=0)

    tx = Transaction(
        sender=sender,
        to=receiver,
        value=10**15,
    )

    blockchain_test(
        pre=pre,
        post={
            sender: Account(balance=10**18, nonce=0),
            receiver: None,
        },
        blocks=[
            Block(
                txs=[tx],
                exception=BlockException.INCORRECT_BLOCK_FORMAT,
                expected_block_access_list=BlockAccessListExpectation(
                    account_expectations={
                        sender: BalAccountExpectation(
                            nonce_changes=[
                                BalNonceChange(
                                    block_access_index=1, post_nonce=1
                                )
                            ],
                        ),
                        receiver: BalAccountExpectation(
                            balance_changes=[
                                BalBalanceChange(
                                    block_access_index=1, post_balance=10**15
                                )
                            ],
                        ),
                    }
                ).modify(duplicate_account(sender)),
            )
        ],
    )


@pytest.mark.valid_from("Amsterdam")
@pytest.mark.exception_test
def test_bal_invalid_account_order(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
) -> None:
    """
    Test that clients reject blocks where BAL has incorrect account ordering.
    """
    sender = pre.fund_eoa(amount=10**18)
    receiver = pre.fund_eoa(amount=0)

    tx = Transaction(
        sender=sender,
        to=receiver,
        value=10**15,
    )

    blockchain_test(
        pre=pre,
        post={
            sender: Account(balance=10**18, nonce=0),
            receiver: None,
        },
        blocks=[
            Block(
                txs=[tx],
                exception=BlockException.INCORRECT_BLOCK_FORMAT,
                expected_block_access_list=BlockAccessListExpectation(
                    account_expectations={
                        sender: BalAccountExpectation(
                            nonce_changes=[
                                BalNonceChange(
                                    block_access_index=1, post_nonce=1
                                )
                            ],
                        ),
                        receiver: BalAccountExpectation(
                            balance_changes=[
                                BalBalanceChange(
                                    block_access_index=1, post_balance=10**15
                                )
                            ],
                        ),
                    }
                ).modify(reverse_accounts()),
            )
        ],
    )


@pytest.mark.valid_from("Amsterdam")
@pytest.mark.exception_test
def test_bal_invalid_complex_corruption(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
) -> None:
    """Test complex BAL corruption with multiple transformations."""
    sender = pre.fund_eoa(amount=10**18)
    receiver = pre.fund_eoa(amount=0)

    storage = Storage({1: 0, 2: 0})  # type: ignore
    contract = pre.deploy_contract(
        code=Op.SSTORE(1, 1) + Op.SSTORE(2, 2),
        storage=storage.canary(),
    )

    tx1 = Transaction(sender=sender, to=contract)

    tx2 = Transaction(
        sender=sender,
        to=receiver,
        value=10**15,
    )

    blockchain_test(
        pre=pre,
        post={
            sender: Account(balance=10**18, nonce=0),
            contract: Account(storage=storage.canary()),
            receiver: None,
        },
        blocks=[
            Block(
                txs=[tx1, tx2],
                exception=BlockException.INVALID_BLOCK_ACCESS_LIST,
                expected_block_access_list=BlockAccessListExpectation(
                    account_expectations={
                        sender: BalAccountExpectation(
                            nonce_changes=[
                                BalNonceChange(
                                    block_access_index=1, post_nonce=1
                                ),
                                BalNonceChange(
                                    block_access_index=2, post_nonce=2
                                ),
                            ],
                        ),
                        contract: BalAccountExpectation(
                            storage_changes=[
                                BalStorageSlot(
                                    slot=0x01,
                                    slot_changes=[
                                        BalStorageChange(
                                            block_access_index=1,
                                            post_value=0x01,
                                        )
                                    ],
                                ),
                                BalStorageSlot(
                                    slot=0x02,
                                    slot_changes=[
                                        BalStorageChange(
                                            block_access_index=1,
                                            post_value=0x02,
                                        )
                                    ],
                                ),
                            ],
                        ),
                        receiver: BalAccountExpectation(
                            balance_changes=[
                                BalBalanceChange(
                                    block_access_index=2, post_balance=10**15
                                )
                            ],
                        ),
                    }
                ).modify(
                    remove_nonces(sender),
                    modify_storage(
                        contract, block_access_index=1, slot=0x01, value=0xFF
                    ),
                    remove_balances(receiver),
                    swap_bal_indices(1, 2),
                ),
            )
        ],
    )


@pytest.mark.valid_from("Amsterdam")
@pytest.mark.exception_test
@pytest.mark.parametrize(
    "scenario",
    [
        "balance_change",
        "access_only",
        "zero_value_call",
        "staticcall",
        "precompile",
        "delegate_target",
        "failed_auth_authority",
        "reverted_frame_read",
    ],
)
def test_bal_invalid_missing_account(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
    fork: Fork,
    scenario: str,
) -> None:
    """
    Test that clients reject blocks where BAL omits an account that was
    touched during block execution.

    Covers an omitted account with a balance change (value transfer
    recipient) and six access-only presences, each a different client
    path to the same empty entry: a ``BALANCE`` read, a zero-value
    ``CALL`` and a ``STATICCALL`` to an EOA, a precompile, the code
    source behind a delegated EOA, the authority of a failed
    authorization, and a read inside a frame that reverts. The presences
    themselves are pinned by the positive tests (for the authority,
    `test_bal_7702_nonce_authorization`); this test is the
    rejection when one is left out.
    """
    sender = pre.fund_eoa(amount=10**18)
    sender_expectation = BalAccountExpectation(
        nonce_changes=[BalNonceChange(block_access_index=1, post_nonce=1)],
    )
    account_expectations: dict
    post: dict
    omitted: Address

    if scenario == "balance_change":
        omitted = pre.fund_eoa(amount=0)
        tx = Transaction(
            sender=sender,
            to=omitted,
            value=10**15,
        )
        post = {
            sender: Account(balance=10**18, nonce=0),
            omitted: None,
        }
        account_expectations = {
            sender: sender_expectation,
            omitted: BalAccountExpectation(
                balance_changes=[
                    BalBalanceChange(block_access_index=1, post_balance=10**15)
                ],
            ),
        }
    elif scenario in ("access_only", "zero_value_call", "staticcall"):
        omitted = pre.fund_eoa(amount=1)
        if scenario == "access_only":
            checker_code = Op.BALANCE(omitted)
        elif scenario == "zero_value_call":
            checker_code = Op.CALL(Op.GAS, omitted, 0, 0, 0, 0, 0)
        elif scenario == "staticcall":
            checker_code = Op.STATICCALL(Op.GAS, omitted, 0, 0, 0, 0)
        else:
            raise ValueError(f"Unknown scenario: {scenario}")
        checker = pre.deploy_contract(code=checker_code)
        tx = Transaction(sender=sender, to=checker)
        post = {
            sender: Account(balance=10**18, nonce=0),
            omitted: Account(balance=1),
            checker: Account(),
        }
        account_expectations = {
            sender: sender_expectation,
            checker: BalAccountExpectation.empty(),
            omitted: BalAccountExpectation.empty(),
        }
    elif scenario == "precompile":
        omitted = fork.precompiles()[0]
        checker = pre.deploy_contract(
            code=Op.CALL(Op.GAS, omitted, 0, 0, 0, 0, 0)
        )
        tx = Transaction(sender=sender, to=checker)
        post = {
            sender: Account(balance=10**18, nonce=0),
            checker: Account(),
        }
        account_expectations = {
            sender: sender_expectation,
            checker: BalAccountExpectation.empty(),
            omitted: BalAccountExpectation.empty(),
        }
    elif scenario == "delegate_target":
        # Calling the delegated EOA loads the code source, and only that.
        omitted = pre.deploy_contract(code=Op.STOP)
        delegated = pre.fund_eoa(amount=0, delegation=omitted)
        tx = Transaction(sender=sender, to=delegated)
        post = {
            sender: Account(balance=10**18, nonce=0),
            delegated: Account(code=Spec7702.delegation_designation(omitted)),
            omitted: Account(),
        }
        account_expectations = {
            sender: sender_expectation,
            delegated: BalAccountExpectation.empty(),
            omitted: BalAccountExpectation.empty(),
        }
    elif scenario == "failed_auth_authority":
        # A wrong nonce leaves the authority read but unchanged.
        omitted = pre.fund_eoa()
        oracle = pre.deploy_contract(code=Op.STOP)
        recipient = pre.fund_eoa(amount=0)
        tx = Transaction(
            sender=sender,
            to=recipient,
            authorization_list=[
                AuthorizationTuple(address=oracle, nonce=5, signer=omitted)
            ],
        )
        post = {
            sender: Account(balance=10**18, nonce=0),
            omitted: Account(nonce=0, code=b""),
        }
        account_expectations = {
            sender: sender_expectation,
            omitted: BalAccountExpectation.empty(),
            oracle: None,
        }
    elif scenario == "reverted_frame_read":
        # Reads survive the frame's revert (EIP-7928 § Reverted frames).
        omitted = pre.fund_eoa(amount=1)
        reverter = pre.deploy_contract(
            code=Op.BALANCE(omitted) + Op.REVERT(0, 0)
        )
        checker = pre.deploy_contract(
            code=Op.CALL(Op.GAS, reverter, 0, 0, 0, 0, 0)
        )
        tx = Transaction(sender=sender, to=checker)
        post = {
            sender: Account(balance=10**18, nonce=0),
            omitted: Account(balance=1),
            checker: Account(),
        }
        account_expectations = {
            sender: sender_expectation,
            checker: BalAccountExpectation.empty(),
            reverter: BalAccountExpectation.empty(),
            omitted: BalAccountExpectation.empty(),
        }
    else:
        raise ValueError(f"Unknown scenario: {scenario}")

    blockchain_test(
        pre=pre,
        post=post,
        blocks=[
            Block(
                txs=[tx],
                exception=BlockException.INVALID_BLOCK_ACCESS_LIST,
                expected_block_access_list=BlockAccessListExpectation(
                    account_expectations=account_expectations,
                ).modify(remove_accounts(omitted)),
            )
        ],
    )


@pytest.mark.valid_from("Amsterdam")
@pytest.mark.exception_test
def test_bal_invalid_missing_withdrawal_account(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
) -> None:
    """
    Test that clients reject blocks where BAL is missing an account
    that was modified only by a withdrawal.

    Alice sends 5 wei to Bob (1 transaction).
    Charlie receives 10 gwei withdrawal.
    BAL is corrupted by removing Charlie's entry entirely.
    Clients must detect that Charlie's balance was modified by the
    withdrawal but has no corresponding BAL entry.
    """
    alice = pre.fund_eoa()
    bob = pre.fund_eoa(amount=0)
    charlie = pre.fund_eoa(amount=0)

    tx = Transaction(
        sender=alice,
        to=bob,
        value=5,
    )

    blockchain_test(
        pre=pre,
        post={
            alice: Account(nonce=0),
            bob: None,
            charlie: None,
        },
        blocks=[
            Block(
                txs=[tx],
                withdrawals=[
                    Withdrawal(
                        index=0,
                        validator_index=0,
                        address=charlie,
                        amount=10,
                    )
                ],
                exception=BlockException.INVALID_BLOCK_ACCESS_LIST,
                expected_block_access_list=BlockAccessListExpectation(
                    account_expectations={
                        alice: BalAccountExpectation(
                            nonce_changes=[
                                BalNonceChange(
                                    block_access_index=1, post_nonce=1
                                )
                            ],
                        ),
                        bob: BalAccountExpectation(
                            balance_changes=[
                                BalBalanceChange(
                                    block_access_index=1, post_balance=5
                                )
                            ],
                        ),
                        charlie: BalAccountExpectation(
                            balance_changes=[
                                BalBalanceChange(
                                    block_access_index=2,
                                    post_balance=10 * 10**9,
                                )
                            ],
                        ),
                    }
                ).modify(remove_accounts(charlie)),
            )
        ],
    )


@pytest.mark.valid_from("Amsterdam")
@pytest.mark.exception_test
@pytest.mark.parametrize(
    "withdrawal_amount,initial_balance",
    [
        pytest.param(10, 0, id="nonzero_amount"),
        pytest.param(0, 1, id="zero_amount_existing_recipient"),
        pytest.param(0, 0, id="zero_amount_new_recipient"),
    ],
)
def test_bal_invalid_missing_withdrawal_account_empty_block(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
    withdrawal_amount: int,
    initial_balance: int,
) -> None:
    """
    Test that clients reject blocks where BAL is missing a withdrawal
    recipient, in a block with no transactions.

    EIP-7928 records the recipient whether or not the amount is non-zero, so
    for a zero-amount withdrawal the BAL entry is the recipient's only trace:
    dropping it leaves both the state root and the gas used untouched.
    """
    charlie = pre.fund_eoa(amount=initial_balance)

    if withdrawal_amount > 0:
        charlie_expectation = BalAccountExpectation(
            balance_changes=[
                BalBalanceChange(
                    block_access_index=1,
                    post_balance=withdrawal_amount * 10**9,
                )
            ],
        )
    else:
        charlie_expectation = BalAccountExpectation.empty()

    blockchain_test(
        pre=pre,
        post={
            charlie: Account(balance=initial_balance)
            if initial_balance > 0
            else Account.NONEXISTENT,
        },
        blocks=[
            Block(
                txs=[],
                withdrawals=[
                    Withdrawal(
                        index=0,
                        validator_index=0,
                        address=charlie,
                        amount=withdrawal_amount,
                    )
                ],
                exception=BlockException.INVALID_BLOCK_ACCESS_LIST,
                expected_block_access_list=BlockAccessListExpectation(
                    account_expectations={
                        charlie: charlie_expectation,
                    }
                ).modify(remove_accounts(charlie)),
            )
        ],
    )


@pytest.mark.valid_from("Amsterdam")
@pytest.mark.exception_test
def test_bal_invalid_surplus_system_address_from_system_call(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
) -> None:
    """
    Test that clients reject a BAL that includes SYSTEM_ADDRESS solely because
    it was the synthetic caller of a pre-execution system operation.
    """
    block_timestamp = 12
    beacon_root = Hash(0xABCDEF)

    blockchain_test(
        pre=pre,
        post={},
        blocks=[
            Block(
                txs=[],
                parent_beacon_block_root=beacon_root,
                timestamp=block_timestamp,
                exception=BlockException.INVALID_BLOCK_ACCESS_LIST,
                expected_block_access_list=BlockAccessListExpectation(
                    account_expectations=beacon_root_system_call_expectations(
                        block_timestamp,
                        beacon_root,
                    )
                ).modify(
                    append_account(
                        BalAccountChange(address=SYSTEM_ADDRESS),
                    )
                ),
            )
        ],
    )


@pytest.mark.valid_from("Amsterdam")
@pytest.mark.exception_test
def test_bal_invalid_balance_value(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
) -> None:
    """
    Test that clients reject blocks where BAL contains incorrect balance value.
    """
    sender = pre.fund_eoa(amount=10**18)
    receiver = pre.fund_eoa(amount=0)

    tx = Transaction(
        sender=sender,
        to=receiver,
        value=10**15,
    )

    blockchain_test(
        pre=pre,
        post={
            sender: Account(balance=10**18, nonce=0),
            receiver: None,
        },
        blocks=[
            Block(
                txs=[tx],
                exception=BlockException.INVALID_BLOCK_ACCESS_LIST,
                expected_block_access_list=BlockAccessListExpectation(
                    account_expectations={
                        receiver: BalAccountExpectation(
                            balance_changes=[
                                BalBalanceChange(
                                    block_access_index=1, post_balance=10**15
                                )
                            ],
                        ),
                    }
                ).modify(
                    modify_balance(
                        receiver, block_access_index=1, balance=999999
                    )
                ),
            )
        ],
    )


@pytest.mark.valid_from("Amsterdam")
@pytest.mark.exception_test
@pytest.mark.parametrize(
    "modifier,lists_a_slot_twice",
    [
        pytest.param(
            lambda idx, **actors: append_change(
                account=actors["oracle"],
                change=BalNonceChange(block_access_index=idx, post_nonce=999),
            ),
            False,
            id="extra_nonce",
        ),
        pytest.param(
            lambda idx, **actors: append_account(
                BalAccountChange(
                    address=actors["charlie"],
                    balance_changes=[
                        BalBalanceChange(
                            block_access_index=idx, post_balance=999
                        )
                    ],
                )
            ),
            False,
            id="extra_balance",
        ),
        pytest.param(
            lambda idx, **actors: append_change(
                account=actors["oracle"],
                change=BalCodeChange(
                    block_access_index=idx, new_code=b"Amsterdam"
                ),
            ),
            False,
            id="extra_code",
        ),
        pytest.param(
            lambda idx, **actors: append_storage(
                address=actors["oracle"],
                slot=0,
                change=BalStorageChange(
                    block_access_index=idx, post_value=0xCAFE
                ),
            ),
            True,
            id="extra_storage_write_touched",
        ),
        pytest.param(
            lambda idx, **actors: append_storage(
                address=actors["oracle"],
                slot=1,
                change=BalStorageChange(
                    block_access_index=idx, post_value=0xCAFE
                ),
            ),
            False,
            id="extra_storage_write_untouched",
        ),
        pytest.param(
            lambda idx, **actors: append_account(
                BalAccountChange(
                    address=actors["charlie"],
                    storage_changes=[
                        BalStorageSlot(
                            slot=0,
                            slot_changes=[
                                BalStorageChange(
                                    block_access_index=idx,
                                    post_value=0xDEAD,
                                )
                            ],
                        )
                    ],
                )
            ),
            False,
            id="extra_storage_write_uninvolved_account",
        ),
        pytest.param(
            lambda idx, **actors: append_account(  # noqa: ARG005
                BalAccountChange(
                    address=actors["charlie"],
                )
            ),
            False,
            id="extra_account_access",
        ),
        pytest.param(
            lambda idx, **actors: append_storage(  # noqa: ARG005
                address=actors["oracle"],
                slot=999,
                read=True,
            ),
            False,
            id="extra_storage_read",
        ),
    ],
)
@pytest.mark.parametrize(
    "bal_index",
    [
        pytest.param(1, id="same_tx"),
        pytest.param(2, id="system_tx"),
        pytest.param(3, id="out_of_bounds"),
    ],
)
@pytest.mark.parametrize("padding", ["none", "to_cap", "past_cap"])
def test_bal_invalid_extraneous_entries(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
    fork: Fork,
    modifier: Callable,
    lists_a_slot_twice: bool,
    bal_index: int,
    padding: str,
) -> None:
    """
    Test that clients reject blocks where BAL contains extraneous entries.

    Alice sends 100 wei to Oracle (1 transaction). Oracle reads storage slot 0.
    Charlie is uninvolved in this transaction.
    A valid BAL is created containing nonce change for Alice, balance change
    and storage read for Oracle which is further modified as:

    - extra_nonce: Extra nonce change for Oracle.
    - extra_balance: Extra balance change for uninvolved Charlie.
    - extra_code: Extra code change for Oracle.
    - extra_storage_write_touched: Extra storage write for an already read slot
      (slot 0) for Oracle.
    - extra_storage_write_untouched: Extra storage write for an unread slot
      (slot 1) for Oracle.
    - extra_storage_write_uninvolved_account: Extra storage write for
      uninvolved account (Charlie) that isn't accessed at all.
    - extra_account_access: Uninvolved account (Charlie) added to BAL entirely.
    - extra_storage_read: Extra storage read for Oracle (slot 999).

    BAL is corrupted with extraneous entries at various block_access_index
    values:
    - bal_index=1: current transaction
    - bal_index=2: system transaction (tx_count + 1)
    - bal_index=3: beyond system transaction (tx_count + 2)

    The forged list is then padded with untouched accounts to exactly the
    item cap, or to one item past it, where the block may also be rejected
    for exceeding the cap.
    """
    transfer_value = 100
    # Small enough to keep the padding short, with room for the transfer.
    block_gas_limit = 2 * fork.minimum_block_gas_limit()
    item_cap = block_gas_limit // fork.gas_costs().BLOCK_ACCESS_LIST_ITEM

    alice = pre.fund_eoa()
    oracle = pre.deploy_contract(code=Op.SLOAD(0), storage={0: 42})
    charlie = pre.fund_eoa(amount=0)
    untouched = [pre.fund_eoa(amount=0) for _ in range(item_cap)]

    if padding == "none":
        padding_modifiers = []
        exception: BlockException | list[BlockException] = (
            BlockException.INVALID_BLOCK_ACCESS_LIST
        )
    elif padding == "to_cap":
        padding_modifiers = [pad_with_untouched_accounts(untouched, item_cap)]
        if lists_a_slot_twice:
            # Counting the encoded entries, not unique keys, puts this list
            # one item over the cap, a second defect next to the duplicate.
            exception = [
                BlockException.INVALID_BLOCK_ACCESS_LIST,
                BlockException.BLOCK_ACCESS_LIST_GAS_LIMIT_EXCEEDED,
            ]
        else:
            exception = BlockException.INVALID_BLOCK_ACCESS_LIST
    elif padding == "past_cap":
        padding_modifiers = [
            pad_with_untouched_accounts(untouched, item_cap + 1)
        ]
        # Over the cap, a client may reject before executing.
        exception = [
            BlockException.INVALID_BLOCK_ACCESS_LIST,
            BlockException.BLOCK_ACCESS_LIST_GAS_LIMIT_EXCEEDED,
        ]
    else:
        raise ValueError(f"Unknown padding: {padding}")

    tx = Transaction(
        sender=alice,
        to=oracle,
        value=transfer_value,
    )

    blockchain_test(
        pre=pre,
        # The block reverts and the post state remains unchanged.
        post=pre,
        genesis_environment=Environment(gas_limit=block_gas_limit),
        blocks=[
            Block(
                txs=[tx],
                exception=exception,
                expected_block_access_list=BlockAccessListExpectation(
                    # Valid BAL expectation: nonce change for Alice,
                    # balance change and storage read for Oracle.
                    account_expectations={
                        alice: BalAccountExpectation(
                            nonce_changes=[
                                BalNonceChange(
                                    block_access_index=1, post_nonce=1
                                )
                            ],
                        ),
                        oracle: BalAccountExpectation(
                            balance_changes=[
                                BalBalanceChange(
                                    block_access_index=1,
                                    post_balance=transfer_value,
                                )
                            ],
                            storage_reads=[0],
                        ),
                    }
                ).modify(
                    # The parameterized modifier is applied to the BAL
                    # which adds an extraneous entry.
                    modifier(
                        idx=bal_index,
                        alice=alice,
                        oracle=oracle,
                        charlie=charlie,
                    ),
                    *padding_modifiers,
                    # An appended account would otherwise break the order,
                    # and the block would be rejected for that instead.
                    sort_accounts_by_address(),
                ),
            )
        ],
    )


@pytest.mark.valid_from("Amsterdam")
@pytest.mark.exception_test
@pytest.mark.parametrize(
    "pre_storage,oracle_expectation,slot_to_inject",
    [
        pytest.param(
            {},
            BalAccountExpectation(
                storage_changes=[
                    BalStorageSlot(
                        slot=0,
                        slot_changes=[
                            BalStorageChange(
                                block_access_index=1, post_value=0x42
                            )
                        ],
                    )
                ],
            ),
            1,
            id="unrelated_slot",
        ),
        pytest.param(
            {0: 0x42},
            BalAccountExpectation(storage_reads=[0]),
            0,
            id="demoted_noop",
        ),
    ],
)
def test_bal_invalid_empty_slot_changes(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
    pre_storage: dict,
    oracle_expectation: BalAccountExpectation,
    slot_to_inject: int,
) -> None:
    """Reject BAL containing a SlotChanges with an empty slot_changes list."""
    alice = pre.fund_eoa()
    oracle = pre.deploy_contract(code=Op.SSTORE(0, 0x42), storage=pre_storage)
    tx = Transaction(sender=alice, to=oracle, gas_limit=1_000_000)

    blockchain_test(
        pre=pre,
        post=pre,
        blocks=[
            Block(
                txs=[tx],
                exception=BlockException.INVALID_BLOCK_ACCESS_LIST,
                expected_block_access_list=BlockAccessListExpectation(
                    account_expectations={
                        alice: BalAccountExpectation(
                            nonce_changes=[
                                BalNonceChange(
                                    block_access_index=1, post_nonce=1
                                )
                            ],
                        ),
                        oracle: oracle_expectation,
                    }
                ).modify(append_empty_slot(oracle, slot=slot_to_inject)),
            )
        ],
    )


@pytest.mark.valid_from("Amsterdam")
@pytest.mark.exception_test
@pytest.mark.parametrize(
    "modifier",
    [
        pytest.param(
            lambda alice, **_: duplicate_nonce_change(alice, 1),
            id="duplicate_nonce_change",
        ),
        pytest.param(
            lambda oracle, **_: duplicate_balance_change(oracle, 1),
            id="duplicate_balance_change",
        ),
        pytest.param(
            lambda created, **_: duplicate_code_change(created, 1),
            id="duplicate_code_change",
        ),
        pytest.param(
            lambda oracle, **_: duplicate_storage_slot(oracle, 1),
            id="duplicate_storage_slot",
        ),
        pytest.param(
            lambda oracle, **_: duplicate_storage_read(oracle, 2),
            id="duplicate_storage_read",
        ),
        pytest.param(
            lambda oracle, **_: duplicate_slot_change(oracle, 1, 1),
            id="duplicate_slot_change",
        ),
        pytest.param(
            lambda oracle, **_: insert_storage_read(oracle, 1),
            id="storage_key_in_both_changes_and_reads",
        ),
    ],
)
def test_bal_invalid_duplicate_entries(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
    modifier: Callable,
) -> None:
    """
    Test that clients reject blocks where BAL contains duplicate entries.

    Oracle writes storage, reads storage, and CREATEs a small contract.
    Verify the EIP-7928 uniqueness constraints: each block_access_index
    must appear at most once per change list (nonce, balance, code,
    slot), each storage key at most once in storage_changes and
    storage_reads, and no key in both.
    """
    alice = pre.fund_eoa()
    deploy_code = b"\x13\x37"
    initcode = Initcode(deploy_code=deploy_code)
    initcode_word = int.from_bytes(bytes(initcode).ljust(32, b"\x00"), "big")
    oracle = pre.deploy_contract(
        code=(
            Op.SSTORE(1, 0x42)
            + Op.SLOAD(2)
            + Op.MSTORE(0, initcode_word)
            + Op.CREATE(0, 0, len(initcode))
        ),
        storage={2: 0x84},
    )
    created = compute_create_address(address=oracle, nonce=1)

    tx = Transaction(
        sender=alice,
        to=oracle,
        value=100,
    )

    blockchain_test(
        pre=pre,
        post=pre,
        blocks=[
            Block(
                txs=[tx],
                exception=BlockException.INVALID_BLOCK_ACCESS_LIST,
                expected_block_access_list=BlockAccessListExpectation(
                    account_expectations={
                        alice: BalAccountExpectation(
                            nonce_changes=[
                                BalNonceChange(
                                    block_access_index=1,
                                    post_nonce=1,
                                ),
                            ],
                        ),
                        oracle: BalAccountExpectation(
                            balance_changes=[
                                BalBalanceChange(
                                    block_access_index=1,
                                    post_balance=100,
                                ),
                            ],
                            storage_changes=[
                                BalStorageSlot(
                                    slot=1,
                                    slot_changes=[
                                        BalStorageChange(
                                            block_access_index=1,
                                            post_value=0x42,
                                        ),
                                    ],
                                ),
                            ],
                            storage_reads=[2],
                        ),
                        created: BalAccountExpectation(
                            code_changes=[
                                BalCodeChange(
                                    block_access_index=1,
                                    new_code=deploy_code,
                                ),
                            ],
                        ),
                    }
                ).modify(
                    modifier(
                        alice=alice,
                        oracle=oracle,
                        created=created,
                    )
                ),
            )
        ],
    )


@pytest.mark.valid_from("Amsterdam")
@pytest.mark.exception_test
@pytest.mark.parametrize(
    "modifier",
    [
        pytest.param(
            lambda oracle, **_: reverse_storage_slots(oracle),
            id="storage_slots_out_of_order",
        ),
        pytest.param(
            lambda oracle, **_: reverse_slot_changes(oracle, 1),
            id="slot_changes_out_of_order",
        ),
        pytest.param(
            lambda oracle, **_: reverse_storage_reads(oracle),
            id="storage_reads_out_of_order",
        ),
        pytest.param(
            lambda alice, **_: reverse_balance_changes(alice),
            id="balance_changes_out_of_order",
        ),
        pytest.param(
            lambda alice, **_: reverse_nonce_changes(alice),
            id="nonce_changes_out_of_order",
        ),
        pytest.param(
            lambda authority, **_: reverse_code_changes(authority),
            id="code_changes_out_of_order",
        ),
    ],
)
def test_bal_invalid_ordering(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
    modifier: Callable,
) -> None:
    """
    Test that clients reject blocks where a list inside one BAL account
    breaks its canonical order: slots and reads by key, changes by block
    access index. Two transactions give every list a second entry.
    """
    alice = pre.fund_eoa()
    authority = pre.fund_eoa(amount=0)
    delegate_a = pre.deploy_contract(code=Op.STOP)
    delegate_b = pre.deploy_contract(code=Op.STOP)
    oracle = pre.deploy_contract(
        code=(
            Op.SSTORE(1, Op.ADD(Op.SLOAD(1), 1))
            + Op.SSTORE(2, 0x43)
            + Op.POP(Op.SLOAD(3))
            + Op.POP(Op.SLOAD(4))
        ),
    )

    txs = [
        Transaction(
            sender=alice,
            to=oracle,
            authorization_list=[
                AuthorizationTuple(
                    address=delegate_a, nonce=0, signer=authority
                )
            ],
        ),
        Transaction(
            sender=alice,
            to=oracle,
            authorization_list=[
                AuthorizationTuple(
                    address=delegate_b, nonce=1, signer=authority
                )
            ],
        ),
    ]

    blockchain_test(
        pre=pre,
        post=pre,
        blocks=[
            Block(
                txs=txs,
                exception=BlockException.INVALID_BLOCK_ACCESS_LIST,
                expected_block_access_list=BlockAccessListExpectation(
                    account_expectations={
                        alice: BalAccountExpectation(
                            nonce_changes=[
                                BalNonceChange(
                                    block_access_index=1, post_nonce=1
                                ),
                                BalNonceChange(
                                    block_access_index=2, post_nonce=2
                                ),
                            ],
                        ),
                        authority: BalAccountExpectation(
                            nonce_changes=[
                                BalNonceChange(
                                    block_access_index=1, post_nonce=1
                                ),
                                BalNonceChange(
                                    block_access_index=2, post_nonce=2
                                ),
                            ],
                            code_changes=[
                                BalCodeChange(
                                    block_access_index=1,
                                    new_code=Spec7702.delegation_designation(
                                        delegate_a
                                    ),
                                ),
                                BalCodeChange(
                                    block_access_index=2,
                                    new_code=Spec7702.delegation_designation(
                                        delegate_b
                                    ),
                                ),
                            ],
                        ),
                        oracle: BalAccountExpectation(
                            storage_changes=[
                                BalStorageSlot(
                                    slot=1,
                                    slot_changes=[
                                        BalStorageChange(
                                            block_access_index=1,
                                            post_value=1,
                                        ),
                                        BalStorageChange(
                                            block_access_index=2,
                                            post_value=2,
                                        ),
                                    ],
                                ),
                                BalStorageSlot(
                                    slot=2,
                                    slot_changes=[
                                        BalStorageChange(
                                            block_access_index=1,
                                            post_value=0x43,
                                        ),
                                    ],
                                ),
                            ],
                            storage_reads=[3, 4],
                        ),
                        delegate_a: None,
                        delegate_b: None,
                    }
                ).modify(
                    modifier(alice=alice, oracle=oracle, authority=authority)
                ),
            )
        ],
    )


@EIPChecklist.BlockHeaderField.Test.ValueBehavior.Reject()
@pytest.mark.valid_from("Amsterdam")
@pytest.mark.exception_test
def test_bal_invalid_hash_mismatch(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
) -> None:
    """
    Test that clients reject blocks where the BAL hash in the header
    does not match the actual BAL content.

    Unlike other invalid BAL tests which corrupt the BAL content while
    keeping the header hash consistent with the corrupted data, this
    test keeps the BAL valid but injects a wrong hash into the header
    via rlp_modifier.
    """
    sender = pre.fund_eoa(amount=10**18)
    receiver = pre.fund_eoa(amount=0)

    tx = Transaction(
        sender=sender,
        to=receiver,
        value=10**15,
    )

    blockchain_test(
        pre=pre,
        post={
            sender: Account(balance=10**18, nonce=0),
            receiver: None,
        },
        blocks=[
            Block(
                txs=[tx],
                rlp_modifier=Header(block_access_list_hash=Hash(1)),
                exception=[
                    BlockException.INVALID_BAL_HASH,
                    BlockException.INVALID_BLOCK_HASH,
                ],
            )
        ],
    )


@pytest.mark.valid_from("Amsterdam")
@pytest.mark.exception_test
@pytest.mark.parametrize(
    "modifier",
    [
        pytest.param(
            lambda oracle, **_: remove_storage(oracle),
            id="missing_storage_change",
        ),
        pytest.param(
            lambda oracle, **_: remove_storage_reads(oracle),
            id="missing_storage_read",
        ),
        pytest.param(
            lambda created, **_: remove_code(created),
            id="missing_code_change",
        ),
        pytest.param(
            lambda created, **_: modify_code(
                created, block_access_index=1, code=b"\xde\xad"
            ),
            id="wrong_code_value",
        ),
    ],
)
def test_bal_invalid_field_entries(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
    modifier: Callable,
) -> None:
    """
    Test that clients reject blocks with missing or incorrect
    field-level BAL entries.

    Oracle writes storage slot 1, reads storage slot 2, and CREATEs a
    small contract. A valid BAL is created containing all changes, then
    corrupted by the parameterized modifier:

    - missing_storage_change: Oracle's storage writes removed.
    - missing_storage_read: Oracle's storage reads removed.
    - missing_code_change: Created contract's code change removed.
    - wrong_code_value: Created contract's deployed bytecode wrong.
    """
    alice = pre.fund_eoa()
    deploy_code = b"\x13\x37"
    initcode = Initcode(deploy_code=deploy_code)
    initcode_word = int.from_bytes(bytes(initcode).ljust(32, b"\x00"), "big")
    oracle = pre.deploy_contract(
        code=(
            Op.SSTORE(1, 0x42)
            + Op.SLOAD(2)
            + Op.MSTORE(0, initcode_word)
            + Op.CREATE(0, 0, len(initcode))
        ),
        storage={2: 0x84},
    )
    created = compute_create_address(address=oracle, nonce=1)

    tx = Transaction(
        sender=alice,
        to=oracle,
        value=100,
    )

    blockchain_test(
        pre=pre,
        post=pre,
        blocks=[
            Block(
                txs=[tx],
                exception=BlockException.INVALID_BLOCK_ACCESS_LIST,
                expected_block_access_list=BlockAccessListExpectation(
                    account_expectations={
                        alice: BalAccountExpectation(
                            nonce_changes=[
                                BalNonceChange(
                                    block_access_index=1,
                                    post_nonce=1,
                                ),
                            ],
                        ),
                        oracle: BalAccountExpectation(
                            balance_changes=[
                                BalBalanceChange(
                                    block_access_index=1,
                                    post_balance=100,
                                ),
                            ],
                            storage_changes=[
                                BalStorageSlot(
                                    slot=1,
                                    slot_changes=[
                                        BalStorageChange(
                                            block_access_index=1,
                                            post_value=0x42,
                                        ),
                                    ],
                                ),
                            ],
                            storage_reads=[2],
                        ),
                        created: BalAccountExpectation(
                            code_changes=[
                                BalCodeChange(
                                    block_access_index=1,
                                    new_code=deploy_code,
                                ),
                            ],
                        ),
                    }
                ).modify(
                    modifier(
                        oracle=oracle,
                        created=created,
                    )
                ),
            )
        ],
    )


@pytest.mark.valid_from("Amsterdam")
@pytest.mark.exception_test
def test_bal_invalid_withdrawal_balance_value(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
) -> None:
    """
    Test that clients reject blocks where BAL contains an incorrect
    balance value for an account modified only by a withdrawal.

    Charlie receives a 10 gwei withdrawal in an empty block.
    BAL is corrupted by changing Charlie's post-balance to 999 instead
    of the correct 10_000_000_000 (10 gwei in wei).
    """
    charlie = pre.fund_eoa(amount=0)

    blockchain_test(
        pre=pre,
        post={
            charlie: None,
        },
        blocks=[
            Block(
                txs=[],
                withdrawals=[
                    Withdrawal(
                        index=0,
                        validator_index=0,
                        address=charlie,
                        amount=10,
                    )
                ],
                exception=BlockException.INVALID_BLOCK_ACCESS_LIST,
                expected_block_access_list=BlockAccessListExpectation(
                    account_expectations={
                        charlie: BalAccountExpectation(
                            balance_changes=[
                                BalBalanceChange(
                                    block_access_index=1,
                                    post_balance=10 * 10**9,
                                )
                            ],
                        ),
                    }
                ).modify(
                    modify_balance(charlie, block_access_index=1, balance=999)
                ),
            )
        ],
    )


@pytest.mark.valid_from("Amsterdam")
@pytest.mark.exception_test
def test_bal_invalid_missing_coinbase(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
    fork: Fork,
) -> None:
    """
    Test that clients reject blocks where BAL is missing the
    coinbase/fee recipient account.

    Alice sends 100 wei to Bob with gas_price > base_fee so the
    coinbase (charlie) receives a non-zero tip. BAL is corrupted
    by removing charlie's entry entirely.
    """
    alice = pre.fund_eoa(amount=10**18)
    bob = pre.fund_eoa(amount=0)
    charlie = pre.fund_eoa(amount=0)

    intrinsic_gas = fork.transaction_intrinsic_cost_calculator()(
        calldata=b"",
        contract_creation=False,
        access_list=[],
        recipient_type=RecipientType.EMPTY_ACCOUNT,
        sends_value=True,
    )
    top_frame_state_gas = fork.transaction_top_frame_state_gas(
        sends_value=True,
        recipient_type=RecipientType.EMPTY_ACCOUNT,
    )
    total_intrinsic_gas = intrinsic_gas + top_frame_state_gas
    gas_price = 0xA

    tx = Transaction(
        sender=alice,
        to=bob,
        value=100,
        gas_limit=total_intrinsic_gas + 1000,
        gas_price=gas_price,
    )

    genesis_env = Environment(base_fee_per_gas=0x7)
    base_fee_per_gas = fork.base_fee_per_gas_calculator()(
        parent_base_fee_per_gas=int(genesis_env.base_fee_per_gas or 0),
        parent_gas_used=0,
        parent_gas_limit=genesis_env.gas_limit,
    )
    tip = (gas_price - base_fee_per_gas) * total_intrinsic_gas

    blockchain_test(
        pre=pre,
        post={},
        genesis_environment=genesis_env,
        blocks=[
            Block(
                txs=[tx],
                fee_recipient=charlie,
                header_verify=Header(base_fee_per_gas=base_fee_per_gas),
                exception=BlockException.INVALID_BLOCK_ACCESS_LIST,
                expected_block_access_list=BlockAccessListExpectation(
                    account_expectations={
                        alice: BalAccountExpectation(
                            nonce_changes=[
                                BalNonceChange(
                                    block_access_index=1, post_nonce=1
                                )
                            ],
                        ),
                        bob: BalAccountExpectation(
                            balance_changes=[
                                BalBalanceChange(
                                    block_access_index=1, post_balance=100
                                )
                            ],
                        ),
                        charlie: BalAccountExpectation(
                            balance_changes=[
                                BalBalanceChange(
                                    block_access_index=1, post_balance=tip
                                )
                            ],
                        ),
                    }
                ).modify(remove_accounts(charlie)),
            )
        ],
    )


@pytest.mark.valid_from("Amsterdam")
@pytest.mark.exception_test
def test_bal_invalid_coinbase_balance_value(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
    fork: Fork,
) -> None:
    """
    Test that clients reject blocks where BAL contains an incorrect
    balance value for the coinbase/fee recipient.

    Same setup as test_bal_invalid_missing_coinbase but the coinbase
    entry is present with a wrong balance (999 instead of the
    actual tip).
    """
    alice = pre.fund_eoa(amount=10**18)
    bob = pre.fund_eoa(amount=0)
    charlie = pre.fund_eoa(amount=0)

    intrinsic_gas = fork.transaction_intrinsic_cost_calculator()(
        calldata=b"",
        contract_creation=False,
        access_list=[],
        recipient_type=RecipientType.EMPTY_ACCOUNT,
        sends_value=True,
    )
    top_frame_state_gas = fork.transaction_top_frame_state_gas(
        sends_value=True,
        recipient_type=RecipientType.EMPTY_ACCOUNT,
    )
    total_intrinsic_gas = intrinsic_gas + top_frame_state_gas
    gas_price = 0xA

    tx = Transaction(
        sender=alice,
        to=bob,
        value=100,
        gas_limit=total_intrinsic_gas + 1000,
        gas_price=gas_price,
    )

    genesis_env = Environment(base_fee_per_gas=0x7)
    base_fee_per_gas = fork.base_fee_per_gas_calculator()(
        parent_base_fee_per_gas=int(genesis_env.base_fee_per_gas or 0),
        parent_gas_used=0,
        parent_gas_limit=genesis_env.gas_limit,
    )
    tip = (gas_price - base_fee_per_gas) * total_intrinsic_gas

    blockchain_test(
        pre=pre,
        post={},
        genesis_environment=genesis_env,
        blocks=[
            Block(
                txs=[tx],
                fee_recipient=charlie,
                header_verify=Header(base_fee_per_gas=base_fee_per_gas),
                exception=BlockException.INVALID_BLOCK_ACCESS_LIST,
                expected_block_access_list=BlockAccessListExpectation(
                    account_expectations={
                        alice: BalAccountExpectation(
                            nonce_changes=[
                                BalNonceChange(
                                    block_access_index=1, post_nonce=1
                                )
                            ],
                        ),
                        bob: BalAccountExpectation(
                            balance_changes=[
                                BalBalanceChange(
                                    block_access_index=1, post_balance=100
                                )
                            ],
                        ),
                        charlie: BalAccountExpectation(
                            balance_changes=[
                                BalBalanceChange(
                                    block_access_index=1, post_balance=tip
                                )
                            ],
                        ),
                    }
                ).modify(
                    modify_balance(charlie, block_access_index=1, balance=999)
                ),
            )
        ],
    )


@pytest.mark.valid_from("Amsterdam")
@pytest.mark.exception_test
@pytest.mark.parametrize(
    "has_withdrawal",
    [
        pytest.param(False, id="empty_block"),
        pytest.param(True, id="withdrawal_only"),
    ],
)
def test_bal_invalid_extraneous_coinbase(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
    has_withdrawal: bool,
) -> None:
    """
    Test that clients reject blocks where BAL contains a spurious
    coinbase entry when the coinbase received no fees.

    Coinbase is only included in BAL when it receives transaction tips.
    In blocks with no transactions, the coinbase receives nothing —
    even if withdrawals modify other accounts' balances.

    - empty_block: No txs, no withdrawals. Only system contracts.
    - withdrawal_only: No txs, one withdrawal to a different address.
      Withdrawals don't pay fees, so coinbase is still untouched.
    """
    coinbase = pre.fund_eoa(amount=0)

    withdrawals = None
    post: dict = {}
    if has_withdrawal:
        recipient = pre.fund_eoa(amount=0)
        withdrawals = [
            Withdrawal(
                index=0,
                validator_index=0,
                address=recipient,
                amount=10,
            )
        ]
        post[recipient] = None

    blockchain_test(
        pre=pre,
        post=post,
        blocks=[
            Block(
                txs=[],
                fee_recipient=coinbase,
                withdrawals=withdrawals,
                exception=BlockException.INVALID_BLOCK_ACCESS_LIST,
                expected_block_access_list=BlockAccessListExpectation(
                    account_expectations={coinbase: None}
                ).modify(
                    append_account(BalAccountChange(address=coinbase)),
                    sort_accounts_by_address(),
                ),
            )
        ],
    )


@pytest.mark.valid_from("Amsterdam")
@pytest.mark.blockchain_test_engine_only
@pytest.mark.exception_test
@pytest.mark.parametrize(
    "invalid_bal_payload",
    [
        pytest.param(b"", id="empty_byte_string"),
        pytest.param(b"\x80", id="rlp_non_list"),
        pytest.param(b"\xc1", id="rlp_truncated_list"),
    ],
)
@pytest.mark.parametrize("header_commits_to", ["canonical_rlp", "payload_rlp"])
def test_bal_invalid_engine_payload_encoding(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
    invalid_bal_payload: bytes,
    header_commits_to: str,
) -> None:
    """
    Reject malformed BAL RLP with both matching and mismatched header
    commitments, so a block-hash check cannot hide missing RLP validation.
    """
    sender = pre.fund_eoa()
    receiver = pre.nonexistent_account()
    tx = Transaction(sender=sender, to=receiver)

    expectation = BlockAccessListExpectation()
    exceptions = [BlockException.INVALID_BLOCK_ACCESS_LIST]
    if header_commits_to == "canonical_rlp":
        expectation = expectation.modify_rlp(
            lambda _: Bytes(invalid_bal_payload)
        )
        exceptions.append(BlockException.INVALID_BLOCK_HASH)
    else:
        expectation = expectation.modify(
            override_rlp(lambda _: Bytes(invalid_bal_payload))
        )

    blockchain_test(
        pre=pre,
        post={
            sender: Account(nonce=0),
            receiver: None,
        },
        blocks=[
            Block(
                txs=[tx],
                expected_block_access_list=expectation,
                exception=exceptions,
            )
        ],
    )


@pytest.mark.valid_from("Amsterdam")
@pytest.mark.blockchain_test_engine_only
@pytest.mark.exception_test
@pytest.mark.parametrize(
    "wrong_list",
    [
        pytest.param(b"\xc0", id="empty_list"),
        pytest.param(b"", id="empty_byte_string"),
        pytest.param(b"\x80", id="rlp_non_list"),
        pytest.param(b"\xc1", id="rlp_truncated_list"),
    ],
)
def test_bal_block_redelivered_with_matching_list(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
    wrong_list: bytes,
) -> None:
    """
    Test that a block rejected for carrying the wrong block access list is
    accepted when it arrives again with the right one.

    Its header, and so its hash, is the same both times, so a client must not
    remember that hash as invalid.
    """
    sender = pre.fund_eoa()
    receiver = pre.nonexistent_account()
    tx = Transaction(sender=sender, to=receiver, value=1)

    # Both blocks build on genesis with the same transaction and timestamp,
    # so they are the same block; only the first delivery's list differs.
    blocks = [
        Block(
            txs=[tx],
            expected_block_access_list=BlockAccessListExpectation().modify_rlp(
                lambda _: Bytes(wrong_list)
            ),
            # A client may reject the list itself or the block hash it
            # derives from it.
            exception=[
                BlockException.INVALID_BLOCK_ACCESS_LIST,
                BlockException.INVALID_BLOCK_HASH,
            ],
        ),
        Block(
            txs=[tx],
            expected_block_access_list=BlockAccessListExpectation(
                account_expectations={
                    sender: BalAccountExpectation(
                        nonce_changes=[
                            BalNonceChange(block_access_index=1, post_nonce=1)
                        ],
                    ),
                    receiver: BalAccountExpectation(
                        balance_changes=[
                            BalBalanceChange(
                                block_access_index=1, post_balance=1
                            )
                        ],
                    ),
                }
            ),
        ),
    ]

    blockchain_test(
        pre=pre,
        post={
            sender: Account(nonce=1),
            receiver: Account(balance=1),
        },
        blocks=blocks,
    )


@pytest.mark.valid_from("Amsterdam")
@pytest.mark.blockchain_test_engine_only
@pytest.mark.exception_test
@pytest.mark.parametrize(
    "field",
    [
        "storage_slot",
        "storage_value",
        "storage_read",
        "balance",
        "block_access_index",
        "nonce",
    ],
)
@pytest.mark.parametrize("header_commits_to", ["canonical_rlp", "payload_rlp"])
def test_bal_invalid_non_minimal_scalar_encoding(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
    field: BalScalarField,
    header_commits_to: str,
) -> None:
    """
    Reject a `newPayload` whose BAL encodes one of its integer scalars with
    a leading zero byte.

    The field is present but not a valid encoding, so the payload is
    invalid rather than the request being malformed.

    With the header committing to the canonical RLP, a client that
    decodes leniently and hashes a re-encoding of the decoded BAL computes
    a matching hash and accepts. With the header committing to the
    payload RLP, a client that decodes leniently and hashes the bytes as
    received accepts instead.

    A strict client may notice the bad scalar while decoding, or only
    once the hash it derives from the payload disagrees with the header;
    both verdicts reject the block, so both are accepted.
    """
    alice = pre.fund_eoa()
    oracle = pre.deploy_contract(code=Op.SSTORE(1, 1) + Op.SLOAD(2))

    tx = Transaction(sender=alice, to=oracle, value=10**15)

    target: Address
    if field == "nonce":
        target = alice
    elif field in (
        "storage_slot",
        "storage_value",
        "storage_read",
        "balance",
        "block_access_index",
    ):
        target = oracle
    else:
        raise ValueError(f"Unhandled field: {field}")

    encoder = encode_scalar_non_minimally(target, field)
    expectation = BlockAccessListExpectation(
        account_expectations={
            alice: BalAccountExpectation(
                nonce_changes=[
                    BalNonceChange(block_access_index=1, post_nonce=1)
                ],
            ),
            oracle: BalAccountExpectation(
                storage_changes=[
                    BalStorageSlot(
                        slot=1,
                        slot_changes=[
                            BalStorageChange(
                                block_access_index=1, post_value=1
                            )
                        ],
                    )
                ],
                storage_reads=[2],
                balance_changes=[
                    BalBalanceChange(block_access_index=1, post_balance=10**15)
                ],
            ),
        }
    )
    if header_commits_to == "canonical_rlp":
        expectation = expectation.modify_rlp(encoder)
    elif header_commits_to == "payload_rlp":
        expectation = expectation.modify(override_rlp(encoder))
    else:
        raise ValueError(f"Unhandled header commitment: {header_commits_to}")

    blockchain_test(
        pre=pre,
        # The block is rejected and the post state remains unchanged.
        post=pre,
        blocks=[
            Block(
                txs=[tx],
                exception=[
                    BlockException.INVALID_BLOCK_ACCESS_LIST,
                    BlockException.INVALID_BLOCK_HASH,
                ],
                expected_block_access_list=expectation,
            )
        ],
    )


@pytest.mark.valid_from("Amsterdam")
@pytest.mark.exception_test
def test_bal_invalid_noop_storage_change(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
) -> None:
    """
    Test that clients reject a BAL storage change whose post-value equals
    the value already present at the start of the transaction.

    Oracle performs a round-trip write: SSTORE(0, 0x42) with slot 0
    already at 0x42. The canonical BAL demotes such a no-op write to a
    storage_reads entry. The BAL is corrupted into exactly the shape a
    builder without no-op demotion would emit: the raw write recorded as
    a storage_changes entry (post_value == pre-tx value) and the read
    dropped.
    """
    alice = pre.fund_eoa()
    oracle = pre.deploy_contract(code=Op.SSTORE(0, 0x42), storage={0: 0x42})

    tx = Transaction(sender=alice, to=oracle, gas_limit=1_000_000)

    blockchain_test(
        pre=pre,
        # The block reverts and the post state remains unchanged.
        post=pre,
        blocks=[
            Block(
                txs=[tx],
                exception=BlockException.INVALID_BLOCK_ACCESS_LIST,
                expected_block_access_list=BlockAccessListExpectation(
                    account_expectations={
                        alice: BalAccountExpectation(
                            nonce_changes=[
                                BalNonceChange(
                                    block_access_index=1, post_nonce=1
                                )
                            ],
                        ),
                        oracle: BalAccountExpectation(
                            storage_reads=[0],
                        ),
                    }
                ).modify(
                    remove_storage_reads(oracle),
                    append_storage(
                        address=oracle,
                        slot=0,
                        change=BalStorageChange(
                            block_access_index=1, post_value=0x42
                        ),
                    ),
                ),
            )
        ],
    )


@pytest.mark.valid_from("Amsterdam")
@pytest.mark.exception_test
@pytest.mark.parametrize(
    "modifier",
    [
        pytest.param(
            lambda oracle, code: append_change(  # noqa: ARG005
                account=oracle,
                change=BalBalanceChange(block_access_index=1, post_balance=0),
            ),
            id="noop_balance_change",
        ),
        pytest.param(
            lambda oracle, code: append_change(  # noqa: ARG005
                account=oracle,
                change=BalNonceChange(block_access_index=1, post_nonce=1),
            ),
            id="noop_nonce_change",
        ),
        pytest.param(
            lambda oracle, code: append_change(
                account=oracle,
                change=BalCodeChange(block_access_index=1, new_code=code),
            ),
            id="noop_code_change",
        ),
    ],
)
def test_bal_invalid_noop_value_change(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
    modifier: Callable,
) -> None:
    """
    Test that clients reject a BAL balance/nonce/code change entry whose
    post-value equals the account's real, unchanged value.

    Oracle legitimately appears in the BAL only via a storage read (slot
    0 is read, not written). Its balance (0), nonce (1), and code are
    never touched by the transaction. The BAL is corrupted by appending
    a change entry for one of these fields whose post-value equals the
    account's actual unchanged value -- distinct from the wrong-value
    corruption covered elsewhere, since here post == pre exactly.
    """
    alice = pre.fund_eoa()
    code = Op.SLOAD(0)
    oracle = pre.deploy_contract(code=code, storage={0: 0x42})

    tx = Transaction(sender=alice, to=oracle)

    blockchain_test(
        pre=pre,
        # The block reverts and the post state remains unchanged.
        post=pre,
        blocks=[
            Block(
                txs=[tx],
                exception=BlockException.INVALID_BLOCK_ACCESS_LIST,
                expected_block_access_list=BlockAccessListExpectation(
                    account_expectations={
                        alice: BalAccountExpectation(
                            nonce_changes=[
                                BalNonceChange(
                                    block_access_index=1, post_nonce=1
                                )
                            ],
                        ),
                        oracle: BalAccountExpectation(
                            storage_reads=[0],
                        ),
                    }
                ).modify(modifier(oracle=oracle, code=code)),
            )
        ],
    )


@pytest.mark.valid_from("Amsterdam")
@pytest.mark.exception_test
def test_bal_invalid_missing_storage_write(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
) -> None:
    """
    Test that clients reject a BAL that omits a storage write that was
    actually performed.

    Writer's storage slot 0 goes from 0 (default) to 1. The BAL is
    corrupted by removing the account's storage_changes entirely.
    Unlike `test_bal_invalid_field_entries[missing_storage_change]`,
    the account has no other changes, so the corrupted entry degrades
    to an access-only (empty) entry -- a shape that is legitimate for
    merely-touched accounts.
    """
    alice = pre.fund_eoa()
    writer = pre.deploy_contract(code=Op.SSTORE(0, 1))

    tx = Transaction(sender=alice, to=writer)

    blockchain_test(
        pre=pre,
        # The block reverts and the post state remains unchanged.
        post=pre,
        blocks=[
            Block(
                txs=[tx],
                exception=BlockException.INVALID_BLOCK_ACCESS_LIST,
                expected_block_access_list=BlockAccessListExpectation(
                    account_expectations={
                        alice: BalAccountExpectation(
                            nonce_changes=[
                                BalNonceChange(
                                    block_access_index=1, post_nonce=1
                                )
                            ],
                        ),
                        writer: BalAccountExpectation(
                            storage_changes=[
                                BalStorageSlot(
                                    slot=0,
                                    slot_changes=[
                                        BalStorageChange(
                                            block_access_index=1,
                                            post_value=1,
                                        )
                                    ],
                                ),
                            ],
                        ),
                    }
                ).modify(remove_storage(writer)),
            )
        ],
    )


@pytest.mark.valid_from("Amsterdam")
@pytest.mark.exception_test
def test_bal_invalid_missing_created_code(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
) -> None:
    """
    Test that clients reject a BAL that omits the deployed code of a
    contract created via a contract-creation transaction.

    Complements `test_bal_invalid_field_entries[missing_code_change]`,
    which covers the CREATE-opcode path.
    """
    alice = pre.fund_eoa()
    runtime_code = Op.STOP
    initcode = Initcode(deploy_code=runtime_code)
    created = compute_create_address(address=alice)

    tx = Transaction(sender=alice, to=None, data=initcode)

    blockchain_test(
        pre=pre,
        # The block reverts and the post state remains unchanged.
        post=pre,
        blocks=[
            Block(
                txs=[tx],
                exception=BlockException.INVALID_BLOCK_ACCESS_LIST,
                expected_block_access_list=BlockAccessListExpectation(
                    account_expectations={
                        alice: BalAccountExpectation(
                            nonce_changes=[
                                BalNonceChange(
                                    block_access_index=1, post_nonce=1
                                )
                            ],
                        ),
                        created: BalAccountExpectation(
                            code_changes=[
                                BalCodeChange(
                                    block_access_index=1,
                                    new_code=runtime_code,
                                )
                            ],
                        ),
                    }
                ).modify(remove_code(created)),
            )
        ],
    )


@pytest.mark.valid_from("Amsterdam")
@pytest.mark.exception_test
def test_bal_invalid_omitted_slot_change_at_index(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
) -> None:
    """
    Test that clients reject a BAL that drops a slot's earlier change
    while keeping its later one, misattributing the slot's first
    recorded change to a later transaction than the one that made it.

    Two transactions each write storage slot 0 of the same contract via
    the transaction's call value. The BAL is corrupted by removing only
    the first transaction's slot_changes entry for slot 0, leaving the
    second transaction's entry as the slot's only recorded change.
    """
    alice = pre.fund_eoa()
    writer = pre.deploy_contract(code=Op.SSTORE(0, Op.CALLVALUE))

    tx1 = Transaction(sender=alice, to=writer, value=1)
    tx2 = Transaction(sender=alice, to=writer, value=2)

    blockchain_test(
        pre=pre,
        # The block reverts and the post state remains unchanged.
        post=pre,
        blocks=[
            Block(
                txs=[tx1, tx2],
                # Clients that execute against the declared BAL see gas
                # diverge before the BAL comparison (e.g. geth, reth).
                exception=[
                    BlockException.INVALID_BLOCK_ACCESS_LIST,
                    BlockException.INVALID_GAS_USED,
                ],
                expected_block_access_list=BlockAccessListExpectation(
                    account_expectations={
                        alice: BalAccountExpectation(
                            nonce_changes=[
                                BalNonceChange(
                                    block_access_index=1, post_nonce=1
                                ),
                                BalNonceChange(
                                    block_access_index=2, post_nonce=2
                                ),
                            ],
                        ),
                        writer: BalAccountExpectation(
                            balance_changes=[
                                BalBalanceChange(
                                    block_access_index=1, post_balance=1
                                ),
                                BalBalanceChange(
                                    block_access_index=2, post_balance=3
                                ),
                            ],
                            storage_changes=[
                                BalStorageSlot(
                                    slot=0,
                                    slot_changes=[
                                        BalStorageChange(
                                            block_access_index=1,
                                            post_value=1,
                                        ),
                                        BalStorageChange(
                                            block_access_index=2,
                                            post_value=2,
                                        ),
                                    ],
                                ),
                            ],
                        ),
                    }
                ).modify(
                    remove_slot_change(writer, slot=0, block_access_index=1)
                ),
            )
        ],
    )


@pytest.mark.valid_from("Amsterdam")
@pytest.mark.exception_test
def test_bal_invalid_phantom_read_on_selfdestruct(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
) -> None:
    """
    Test that clients reject a BAL with a phantom storage read for an
    account created and destroyed within the same transaction.

    A contract-creation transaction's init code immediately
    SELFDESTRUCTs, sending its endowment to beneficiary, without ever
    returning runtime code. Per EIP-6780 the created account is created
    and destroyed within the same transaction, so it has zero net BAL
    changes (its balance and code never persist), but the account still
    legitimately appears in the BAL as an entry with empty changes. The
    BAL is corrupted by injecting a phantom storage read for a slot the
    account never touched.
    """
    alice = pre.fund_eoa()
    beneficiary = pre.fund_eoa(amount=0)
    endowment = 100
    phantom_slot = 0x07

    initcode = Op.SELFDESTRUCT(beneficiary)
    created = compute_create_address(address=alice)

    tx = Transaction(sender=alice, to=None, data=initcode, value=endowment)

    blockchain_test(
        pre=pre,
        # The block reverts and the post state remains unchanged.
        post=pre,
        blocks=[
            Block(
                txs=[tx],
                exception=BlockException.INVALID_BLOCK_ACCESS_LIST,
                expected_block_access_list=BlockAccessListExpectation(
                    account_expectations={
                        alice: BalAccountExpectation(
                            nonce_changes=[
                                BalNonceChange(
                                    block_access_index=1, post_nonce=1
                                )
                            ],
                        ),
                        created: BalAccountExpectation.empty(),
                        beneficiary: BalAccountExpectation(
                            balance_changes=[
                                BalBalanceChange(
                                    block_access_index=1,
                                    post_balance=endowment,
                                )
                            ],
                        ),
                    }
                ).modify(insert_storage_read(created, phantom_slot)),
            )
        ],
    )


@pytest.mark.valid_from("Amsterdam")
@pytest.mark.exception_test
@pytest.mark.parametrize(
    "modifier",
    [
        pytest.param(remove_accounts, id="missing_entry"),
        pytest.param(remove_storage_reads, id="missing_reads"),
    ],
)
# The deposit contract keeps no queue, so it has no slots to read.
@pytest.mark.with_all_system_contract_request_types(
    selector=lambda cls: issubclass(cls, FeeSystemContractRequest)
)
def test_bal_invalid_missing_request_predeploy_accesses(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
    request_class: Type[FeeSystemContractRequest],
    modifier: Callable,
) -> None:
    """
    Reject a BAL that hides the queue slots the post-execution system call
    read from a request predeploy, either by dropping the predeploy's entry
    outright or by clearing only its storage reads.

    Nothing but the BAL records those reads, so the block stays
    self-consistent on state root and gas.
    """
    predeploy = request_class.system_contract_address
    queue_slots = [
        request_class.excess_slot,
        request_class.count_slot,
        request_class.queue_head_slot,
        request_class.queue_tail_slot,
    ]
    blockchain_test(
        pre=pre,
        post={},
        blocks=[
            Block(
                txs=[],
                exception=BlockException.INVALID_BLOCK_ACCESS_LIST,
                expected_block_access_list=BlockAccessListExpectation(
                    account_expectations={
                        predeploy: BalAccountExpectation(
                            storage_reads=queue_slots,
                            storage_changes=[],
                        ),
                        SYSTEM_ADDRESS: None,
                    }
                ).modify(modifier(predeploy)),
            )
        ],
    )


@pytest.mark.valid_from("Amsterdam")
@pytest.mark.exception_test
def test_bal_invalid_missing_pre_block_system_call_read(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
) -> None:
    """
    Reject a BAL that drops the storage read made by the pre-execution
    beacon-root system call.

    With a zero parent beacon root the root slot is rewritten with its
    current value, which EIP-7928 records as a read next to the timestamp
    slot write. The timestamp and the zero root are the framework defaults,
    spelled out here because the scenario turns on both.
    """
    block_timestamp = 12
    timestamp_slot, root_slot = get_beacon_root_slots(block_timestamp)
    blockchain_test(
        pre=pre,
        post={},
        blocks=[
            Block(
                txs=[],
                timestamp=block_timestamp,
                parent_beacon_block_root=Hash(0),
                exception=BlockException.INVALID_BLOCK_ACCESS_LIST,
                expected_block_access_list=BlockAccessListExpectation(
                    account_expectations={
                        BEACON_ROOTS_ADDRESS: BalAccountExpectation(
                            storage_changes=[
                                BalStorageSlot(
                                    slot=timestamp_slot,
                                    slot_changes=[
                                        BalStorageChange(
                                            block_access_index=0,
                                            post_value=block_timestamp,
                                        )
                                    ],
                                ),
                            ],
                            storage_reads=[root_slot],
                        ),
                        SYSTEM_ADDRESS: None,
                    }
                ).modify(remove_storage_reads(BEACON_ROOTS_ADDRESS)),
            )
        ],
    )


@pytest.mark.valid_from("Amsterdam")
@pytest.mark.exception_test
def test_bal_invalid_noop_system_call_write_as_change(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
) -> None:
    """
    Reject a BAL that records the beacon-root system call's no-op write
    as a storage change rather than a read.

    A zero parent beacon root rewrites the root slot with the value it
    already holds. A client that lists the slots a call wrote, instead
    of diffing them against the value the block access index started
    with, would report the change this BAL carries.
    """
    block_timestamp = 12
    timestamp_slot, root_slot = get_beacon_root_slots(block_timestamp)
    # The spurious change is appended, so it has to sort last or the
    # block would be rejected for ordering instead.
    assert root_slot > timestamp_slot, (
        "expected the root slot to sort after the timestamp slot"
    )
    blockchain_test(
        pre=pre,
        post={},
        blocks=[
            Block(
                txs=[],
                timestamp=block_timestamp,
                parent_beacon_block_root=Hash(0),
                exception=BlockException.INVALID_BLOCK_ACCESS_LIST,
                expected_block_access_list=BlockAccessListExpectation(
                    account_expectations={
                        BEACON_ROOTS_ADDRESS: BalAccountExpectation(
                            storage_changes=[
                                BalStorageSlot(
                                    slot=timestamp_slot,
                                    slot_changes=[
                                        BalStorageChange(
                                            block_access_index=0,
                                            post_value=block_timestamp,
                                        )
                                    ],
                                ),
                            ],
                            storage_reads=[root_slot],
                        ),
                        SYSTEM_ADDRESS: None,
                    }
                ).modify(
                    remove_storage_reads(BEACON_ROOTS_ADDRESS),
                    append_storage(
                        BEACON_ROOTS_ADDRESS,
                        root_slot,
                        BalStorageChange(block_access_index=0, post_value=0),
                    ),
                ),
            )
        ],
    )


@pytest.mark.valid_from("Amsterdam")
@pytest.mark.exception_test
@pytest.mark.parametrize(
    "system_contract",
    [
        pytest.param(HISTORY_STORAGE_ADDRESS, id="history_storage"),
        pytest.param(BEACON_ROOTS_ADDRESS, id="beacon_roots"),
    ],
)
def test_bal_invalid_missing_system_contract_entry(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
    system_contract: Address,
) -> None:
    """
    Reject a BAL that omits a system contract written by a pre-execution
    system call, in a block with no transactions.
    """
    block_timestamp = 12
    beacon_root = Hash(0xABCDEF)
    blockchain_test(
        pre=pre,
        post={},
        blocks=[
            Block(
                txs=[],
                timestamp=block_timestamp,
                parent_beacon_block_root=beacon_root,
                exception=BlockException.INVALID_BLOCK_ACCESS_LIST,
                expected_block_access_list=BlockAccessListExpectation(
                    account_expectations={
                        # Block 1 stores its parent's (genesis) hash.
                        **block_hash_system_call_expectations(0),
                        **beacon_root_system_call_expectations(
                            block_timestamp,
                            beacon_root,
                        ),
                    }
                ).modify(remove_accounts(system_contract)),
            )
        ],
    )
