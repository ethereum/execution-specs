"""
Tests for EIP-7928 BAL cross-index tracking.

Tests that state changes are correctly tracked across different block indices:
- Index 1..N: Execution transactions
- Index N+1: Post-execution system operations

Includes tests for system contracts (withdrawal/consolidation) cross-index
tracking and NOOP filtering behavior.
"""

import pytest
from execution_testing import (
    Account,
    Address,
    Alloc,
    BalAccountAbsentValues,
    BalAccountExpectation,
    BalBalanceChange,
    BalCodeChange,
    BalNonceChange,
    BalStorageChange,
    BalStorageSlot,
    Block,
    BlockAccessListExpectation,
    BlockchainTestFiller,
    Bytecode,
    ConsolidationRequest,
    Fork,
    Initcode,
    Op,
    SystemCallPhase,
    Transaction,
    Withdrawal,
    WithdrawalRequest,
    compute_create_address,
)
from execution_testing import Macros as Om

from .spec import ref_spec_7928
from .test_block_access_lists_eip2935 import HISTORY_STORAGE_ADDRESS
from .test_block_access_lists_eip4788 import (
    BEACON_ROOTS_ADDRESS,
    SYSTEM_ADDRESS,
)

REFERENCE_SPEC_GIT_PATH = ref_spec_7928.git_path
REFERENCE_SPEC_VERSION = ref_spec_7928.version

pytestmark = pytest.mark.valid_from("Amsterdam")

WITHDRAWAL_REQUEST_ADDRESS = WithdrawalRequest.system_contract_address
CONSOLIDATION_REQUEST_ADDRESS = ConsolidationRequest.system_contract_address


def test_bal_withdrawal_contract_cross_index(
    pre: Alloc,
    blockchain_test: BlockchainTestFiller,
) -> None:
    """
    Test that the withdrawal system contract shows storage changes at both
    index 1 (during transaction) and index 2 (during post-execution).

    This verifies that slots 0x01 and 0x03 are:
    1. Incremented during the transaction (index 1)
    2. Reset during post-execution (index 2)
    """
    sender = pre.fund_eoa()

    withdrawal_calldata = (
        (b"\x01" + b"\x00" * 47)  # validator pubkey
        + (b"\x00" * 8)  # amount
    )

    tx = Transaction(
        sender=sender,
        to=WITHDRAWAL_REQUEST_ADDRESS,
        value=1,
        data=withdrawal_calldata,
    )

    blockchain_test(
        pre=pre,
        blocks=[
            Block(
                txs=[tx],
                expected_block_access_list=BlockAccessListExpectation(
                    account_expectations={
                        WITHDRAWAL_REQUEST_ADDRESS: BalAccountExpectation(
                            # slots 0x01 and 0x03 change at BOTH indices
                            storage_changes=[
                                BalStorageSlot(
                                    slot=0x01,  # Request count
                                    slot_changes=[
                                        BalStorageChange(
                                            # Incremented during tx
                                            block_access_index=1,
                                            post_value=1,
                                        ),
                                        BalStorageChange(
                                            # Reset during post-exec
                                            block_access_index=2,
                                            post_value=0,
                                        ),
                                    ],
                                ),
                                BalStorageSlot(
                                    slot=0x03,  # Target count
                                    slot_changes=[
                                        BalStorageChange(
                                            # Incremented during tx
                                            block_access_index=1,
                                            post_value=1,
                                        ),
                                        BalStorageChange(
                                            # Reset during post-exec
                                            block_access_index=2,
                                            post_value=0,
                                        ),
                                    ],
                                ),
                            ],
                        ),
                    }
                ),
            )
        ],
        post={},
    )


def test_bal_consolidation_contract_cross_index(
    pre: Alloc,
    blockchain_test: BlockchainTestFiller,
) -> None:
    """
    Test that the consolidation system contract shows storage changes at both
    index 1 (during transaction) and index 2 (during post-execution).
    """
    sender = pre.fund_eoa()

    consolidation_calldata = (
        (b"\x01" + b"\x00" * 47)  # source pubkey
        + (b"\x02" + b"\x00" * 47)  # target pubkey
    )

    tx = Transaction(
        sender=sender,
        to=CONSOLIDATION_REQUEST_ADDRESS,
        value=1,
        data=consolidation_calldata,
    )

    blockchain_test(
        pre=pre,
        blocks=[
            Block(
                txs=[tx],
                expected_block_access_list=BlockAccessListExpectation(
                    account_expectations={
                        CONSOLIDATION_REQUEST_ADDRESS: BalAccountExpectation(
                            storage_changes=[
                                BalStorageSlot(
                                    slot=0x01,
                                    slot_changes=[
                                        BalStorageChange(
                                            # Incremented during tx
                                            block_access_index=1,
                                            post_value=1,
                                        ),
                                        BalStorageChange(
                                            # Reset during post-exec
                                            block_access_index=2,
                                            post_value=0,
                                        ),
                                    ],
                                ),
                                BalStorageSlot(
                                    slot=0x03,
                                    slot_changes=[
                                        BalStorageChange(
                                            # Incremented during tx
                                            block_access_index=1,
                                            post_value=1,
                                        ),
                                        BalStorageChange(
                                            # Reset during post-exec
                                            block_access_index=2,
                                            post_value=0,
                                        ),
                                    ],
                                ),
                            ],
                        ),
                    }
                ),
            )
        ],
        post={},
    )


def test_bal_noop_write_filtering(
    pre: Alloc,
    blockchain_test: BlockchainTestFiller,
) -> None:
    """
    Test that NOOP writes (writing same value or 0 to empty) are filtered.

    This verifies that:
    1. Writing 0 to an uninitialized slot doesn't appear in BAL
    2. Writing the same value to a slot doesn't appear in BAL
    3. Only actual changes are tracked
    """
    test_code = Bytecode(
        # Write 0 to uninitialized slot 1 (noop)
        Op.SSTORE(1, 0)
        # Write 42 to slot 2
        + Op.SSTORE(2, 42)
        # Write 100 to slot 3 (will be same as pre-state, should be filtered)
        + Op.SSTORE(3, 100)
        # Write 200 to slot 4 (different from pre-state 150, should appear)
        + Op.SSTORE(4, 200)
    )

    sender = pre.fund_eoa()
    test_address = pre.deploy_contract(
        code=test_code,
        storage={3: 100, 4: 150},
    )

    tx = Transaction(sender=sender, to=test_address)

    # Expected BAL should only show actual changes
    expected_block_access_list = BlockAccessListExpectation(
        account_expectations={
            test_address: BalAccountExpectation(
                storage_changes=[
                    BalStorageSlot(
                        slot=2,
                        slot_changes=[
                            BalStorageChange(
                                block_access_index=1, post_value=42
                            ),
                        ],
                    ),
                    BalStorageSlot(
                        slot=4,
                        slot_changes=[
                            BalStorageChange(
                                block_access_index=1, post_value=200
                            ),
                        ],
                    ),
                ],
            ),
        }
    )

    block = Block(
        txs=[tx],
        expected_block_access_list=expected_block_access_list,
    )

    blockchain_test(
        pre=pre,
        blocks=[block],
        post={
            test_address: Account(storage={2: 42, 3: 100, 4: 200}),
        },
    )


def test_bal_intra_tx_round_trip_after_prior_tx_write(
    pre: Alloc,
    blockchain_test: BlockchainTestFiller,
) -> None:
    """
    Verify a per-tx no-op SSTORE round-trip is not recorded as a storage
    change when an earlier tx in the same block wrote the slot.

    Per EIP-7928 §Storage, a write is compared against "the storage value
    as of immediately before the current `block_access_index` (i.e., the
    cumulative state from all prior indices, falling back to the pre-block
    state)", and "a no-op write MUST NOT remove `storage_changes` entries
    from earlier indices for the same slot".

    Both txs call the same contract whose runtime SSTOREs 0xff then 0x42
    to slot 1. Tx 1 changes slot 1 from 0 to 0x42 (real change). Tx 1's
    write becomes tx 2's baseline, so tx 2's 0x42 -> 0xff -> 0x42 nets to
    a no-op and only tx 1 appears in `storage_changes` (with tx 1's entry
    left intact).
    """
    # Runtime: write 0xff to slot 1, then write 0x42 to slot 1, STOP.
    # The two SSTOREs hit the journal at every call, but the net effect
    # on the slot is `pre_value -> 0x42` — a no-op when pre_value == 0x42.
    contract_code = Bytecode(Op.SSTORE(1, 0xFF) + Op.SSTORE(1, 0x42) + Op.STOP)
    contract = pre.deploy_contract(code=contract_code)

    sender_a = pre.fund_eoa()
    sender_b = pre.fund_eoa()

    # Both txs go into the same block; tx 1 makes the real 0 -> 0x42
    # change, tx 2 starts from 0x42 and ends at 0x42 (per-tx no-op).
    tx_1 = Transaction(sender=sender_a, to=contract)
    tx_2 = Transaction(sender=sender_b, to=contract)

    expected_block_access_list = BlockAccessListExpectation(
        account_expectations={
            contract: BalAccountExpectation(
                # Only tx 1's real change appears. Tx 2's same-value
                # round-trip MUST be classified as a read for tx 2.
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
                # `storage_changes` is only verified as a sub-sequence
                # at fill time, so this additional check guards against a
                # reference regression that emits tx 2's no-op as a
                # spurious index-2 change.
                absent_values=BalAccountAbsentValues(
                    storage_changes=[
                        BalStorageSlot(
                            slot=1,
                            slot_changes=[
                                BalStorageChange(
                                    block_access_index=2, post_value=0x42
                                ),
                            ],
                        ),
                    ],
                ),
            ),
            sender_a: BalAccountExpectation(
                nonce_changes=[
                    BalNonceChange(block_access_index=1, post_nonce=1),
                ],
            ),
            sender_b: BalAccountExpectation(
                nonce_changes=[
                    BalNonceChange(block_access_index=2, post_nonce=1),
                ],
            ),
        }
    )

    blockchain_test(
        pre=pre,
        blocks=[
            Block(
                txs=[tx_1, tx_2],
                expected_block_access_list=expected_block_access_list,
            ),
        ],
        post={contract: Account(storage={1: 0x42})},
    )


def test_bal_system_contract_noop_filtering(
    pre: Alloc,
    blockchain_test: BlockchainTestFiller,
) -> None:
    """
    Test that system contract post-execution calls filter net-zero
    storage writes.

    When no transaction interacts with withdrawal/consolidation contracts
    during a block, the post-execution system calls read storage slots
    0-3 but don't modify them. These should appear as storage READS,
    not storage CHANGES.
    """
    sender = pre.fund_eoa()
    receiver = pre.fund_eoa(amount=0)

    # simple transfer that doesn't interact with system contracts
    tx = Transaction(
        sender=sender,
        to=receiver,
        value=100,
    )

    # withdrawal and consolidation contracts should NOT have any storage
    # changes since they weren't modified - only reads occurred during
    # post-execution system calls
    expected_block_access_list = BlockAccessListExpectation(
        account_expectations={
            WITHDRAWAL_REQUEST_ADDRESS: BalAccountExpectation(
                storage_changes=[],
                storage_reads=[0x00, 0x01, 0x02, 0x03],
            ),
            CONSOLIDATION_REQUEST_ADDRESS: BalAccountExpectation(
                storage_changes=[],
                storage_reads=[0x00, 0x01, 0x02, 0x03],
            ),
        }
    )

    blockchain_test(
        pre=pre,
        blocks=[
            Block(
                txs=[tx],
                expected_block_access_list=expected_block_access_list,
            )
        ],
        post={
            receiver: Account(balance=100),
        },
    )


def test_bal_withdrawal_predeploy_balance_observed_cross_tx(
    pre: Alloc,
    blockchain_test: BlockchainTestFiller,
) -> None:
    """
    Test that a subsequent transaction observes the post-state balance of the
    withdrawal predeploy after a prior transaction in the same block paid the
    withdrawal fee.

    Within one block:
      - tx 0: EOA sends `fee` wei to WITHDRAWAL_REQUEST_PREDEPLOY with a valid
        withdrawal-request calldata. The predeploy retains the fee, so its
        balance transitions 0 -> fee (BAL balance_change at index 1).
      - tx 1: calls a reader contract that performs
        `SSTORE(0, BALANCE(WITHDRAWAL_REQUEST_PREDEPLOY))`.

    Per EIP-7928, the BAL prefix consumed by tx 1's execution must include
    tx 0's balance change for the predeploy, so the BALANCE opcode returns
    `fee` and slot 0 of the reader ends at `fee`. The predeploy is also
    touched by the prepare-block system call (storage reads at slots 0-3),
    making its address one whose pre-block snapshot would otherwise mask the
    BAL overlay if consulted ahead of the BAL prefix.
    """
    fee = 1  # WithdrawalRequest.get_fee(0) with no excess; one request fits.
    withdrawal_calldata = (
        (b"\x01" + b"\x00" * 47)  # 48-byte validator pubkey
        + (b"\x00" * 8)  # 8-byte amount
    )

    sender_0 = pre.fund_eoa()
    sender_1 = pre.fund_eoa()

    reader = pre.deploy_contract(
        code=Bytecode(
            Op.SSTORE(
                0,
                Op.BALANCE(WITHDRAWAL_REQUEST_ADDRESS),
            )
            + Op.STOP
        ),
    )

    tx_pay_fee = Transaction(
        sender=sender_0,
        to=WITHDRAWAL_REQUEST_ADDRESS,
        value=fee,
        data=withdrawal_calldata,
    )

    tx_read_balance = Transaction(sender=sender_1, to=reader)

    expected_block_access_list = BlockAccessListExpectation(
        account_expectations={
            # Predeploy: tx 0 records the fee as a BAL balance_change at
            # index 1; the framework also verifies the system-call storage
            # behaviour through its own post-execution invariants.
            WITHDRAWAL_REQUEST_ADDRESS: BalAccountExpectation(
                balance_changes=[
                    BalBalanceChange(
                        block_access_index=1,
                        post_balance=fee,
                    ),
                ],
            ),
            # Reader: tx 1 stores the predeploy balance at slot 0.
            # If the consumed BAL prefix did not surface tx 0's balance
            # change to BALANCE, post_value would be 0 and the assertion
            # below would fail.
            reader: BalAccountExpectation(
                storage_changes=[
                    BalStorageSlot(
                        slot=0,
                        slot_changes=[
                            BalStorageChange(
                                block_access_index=2,
                                post_value=fee,
                            ),
                        ],
                    ),
                ],
            ),
            sender_0: BalAccountExpectation(
                nonce_changes=[
                    BalNonceChange(block_access_index=1, post_nonce=1),
                ],
            ),
            sender_1: BalAccountExpectation(
                nonce_changes=[
                    BalNonceChange(block_access_index=2, post_nonce=1),
                ],
            ),
        }
    )

    blockchain_test(
        pre=pre,
        blocks=[
            Block(
                txs=[tx_pay_fee, tx_read_balance],
                expected_block_access_list=expected_block_access_list,
            ),
        ],
        post={
            reader: Account(storage={0: fee}),
        },
    )


def _system_contracts_called(
    fork: Fork, phase: SystemCallPhase
) -> list[Address]:
    """Return the fork's system contracts the block calls in `phase`."""
    return sorted(
        address
        for address, called in fork.system_contract_call_phases().items()
        if called == phase
    )


# Note: This is a valid test, but the check is deferred to Bogota
# because it has no meaningful effect in Amsterdam.
@pytest.mark.valid_from("Bogota")
@pytest.mark.pre_alloc_mutable()
def test_bal_post_execution_calls_net_storage_at_last_index(
    pre: Alloc,
    blockchain_test: BlockchainTestFiller,
    fork: Fork,
) -> None:
    """
    Two post-execution system calls write the same account at the last
    block access index: writes are netted over the whole index, not per
    call. The slot holding the last caller pins the call order.
    """
    # The request predeploys carry this because EIP-7002 and EIP-7251
    # require the EVM call, while EIP-2935 and EIP-4788 let a client skip
    # the EVM and write the storage itself, so substituted code there
    # would test a choice the client is free to make.
    post_execution = _system_contracts_called(
        fork, SystemCallPhase.AFTER_TRANSACTIONS
    )
    assert {
        WITHDRAWAL_REQUEST_ADDRESS,
        CONSOLIDATION_REQUEST_ADDRESS,
    }.issubset(post_execution), (
        "the request predeploys are no longer called after transactions"
    )

    toggle_slot = 1
    counter_slot = 2
    last_caller_slot = 3

    # Requests are made in ascending request type, so the withdrawal
    # contract runs first and calls the consolidation contract, whose
    # own system call then runs the same code a second time.
    pre.update_account(
        CONSOLIDATION_REQUEST_ADDRESS,
        nonce=1,
        code=Op.SSTORE(toggle_slot, Op.ISZERO(Op.SLOAD(toggle_slot)))
        + Op.SSTORE(counter_slot, Op.ADD(Op.SLOAD(counter_slot), 1))
        + Op.SSTORE(last_caller_slot, Op.CALLER)
        + Op.POP(Op.CREATE(0, 0, 0)),
    )
    pre.update_account(
        WITHDRAWAL_REQUEST_ADDRESS,
        code=Op.POP(Op.CALL(address=CONSOLIDATION_REQUEST_ADDRESS)),
    )
    created = [
        compute_create_address(
            address=CONSOLIDATION_REQUEST_ADDRESS, nonce=nonce
        )
        for nonce in (1, 2)
    ]

    blockchain_test(
        pre=pre,
        blocks=[
            Block(
                txs=[],
                expected_block_access_list=BlockAccessListExpectation(
                    account_expectations={
                        CONSOLIDATION_REQUEST_ADDRESS: BalAccountExpectation(
                            storage_changes=[
                                BalStorageSlot(
                                    slot=counter_slot,
                                    slot_changes=[
                                        BalStorageChange(
                                            block_access_index=1,
                                            post_value=2,
                                        )
                                    ],
                                ),
                                BalStorageSlot(
                                    slot=last_caller_slot,
                                    slot_changes=[
                                        BalStorageChange(
                                            block_access_index=1,
                                            post_value=SYSTEM_ADDRESS,
                                        )
                                    ],
                                ),
                            ],
                            storage_reads=[toggle_slot],
                            nonce_changes=[
                                BalNonceChange(
                                    block_access_index=1, post_nonce=3
                                )
                            ],
                        ),
                        **{
                            address: BalAccountExpectation(
                                nonce_changes=[
                                    BalNonceChange(
                                        block_access_index=1, post_nonce=1
                                    )
                                ],
                                code_changes=[],
                            )
                            for address in created
                        },
                        WITHDRAWAL_REQUEST_ADDRESS: (
                            BalAccountExpectation.empty()
                        ),
                        SYSTEM_ADDRESS: None,
                    }
                ),
            )
        ],
        post={
            CONSOLIDATION_REQUEST_ADDRESS: Account(
                nonce=3,
                storage={
                    toggle_slot: 0,
                    counter_slot: 2,
                    last_caller_slot: SYSTEM_ADDRESS,
                },
            ),
            **{address: Account(nonce=1, code=b"") for address in created},
        },
    )


@pytest.mark.pre_alloc_mutable()
def test_bal_same_index_call_keeps_one_nonce_and_code_change(
    pre: Alloc,
    blockchain_test: BlockchainTestFiller,
    fork: Fork,
) -> None:
    """
    Ensure funding a contract created earlier at the same block access index
    leaves one nonce change and one code change for it.

    The withdrawal predeploy's system call creates the contract and the
    consolidation predeploy's call, which runs after it, sends it value.
    """
    post_execution = _system_contracts_called(
        fork, SystemCallPhase.AFTER_TRANSACTIONS
    )
    assert {
        WITHDRAWAL_REQUEST_ADDRESS,
        CONSOLIDATION_REQUEST_ADDRESS,
    }.issubset(post_execution), (
        "the request predeploys are no longer called after transactions"
    )

    endowment = 1
    deploy_code = Op.STOP
    initcode = Initcode(deploy_code=deploy_code)
    pre.update_account(
        WITHDRAWAL_REQUEST_ADDRESS,
        nonce=1,
        code=Om.MSTORE(initcode, 0)
        + Op.POP(Op.CREATE(offset=0, size=len(initcode))),
    )
    created = compute_create_address(
        address=WITHDRAWAL_REQUEST_ADDRESS, nonce=1
    )
    # Recording the contract's code size proves this call runs after the
    # create; in the other order the test would pass without reaching the
    # branches. A zero-value call would not write the contract at all.
    code_size_slot = 0
    pre.update_account(
        CONSOLIDATION_REQUEST_ADDRESS,
        balance=endowment,
        code=Op.SSTORE(code_size_slot, Op.EXTCODESIZE(created))
        + Op.POP(Op.CALL(address=created, value=endowment)),
    )

    blockchain_test(
        pre=pre,
        blocks=[
            Block(
                txs=[],
                expected_block_access_list=BlockAccessListExpectation(
                    account_expectations={
                        WITHDRAWAL_REQUEST_ADDRESS: BalAccountExpectation(
                            nonce_changes=[
                                BalNonceChange(
                                    block_access_index=1, post_nonce=2
                                )
                            ],
                        ),
                        CONSOLIDATION_REQUEST_ADDRESS: BalAccountExpectation(
                            storage_changes=[
                                BalStorageSlot(
                                    slot=code_size_slot,
                                    slot_changes=[
                                        BalStorageChange(
                                            block_access_index=1,
                                            post_value=len(deploy_code),
                                        )
                                    ],
                                ),
                            ],
                            balance_changes=[
                                BalBalanceChange(
                                    block_access_index=1, post_balance=0
                                )
                            ],
                        ),
                        created: BalAccountExpectation(
                            nonce_changes=[
                                BalNonceChange(
                                    block_access_index=1, post_nonce=1
                                )
                            ],
                            code_changes=[
                                BalCodeChange(
                                    block_access_index=1,
                                    new_code=bytes(deploy_code),
                                )
                            ],
                            balance_changes=[
                                BalBalanceChange(
                                    block_access_index=1,
                                    post_balance=endowment,
                                )
                            ],
                        ),
                        SYSTEM_ADDRESS: None,
                    }
                ),
            )
        ],
        post={
            WITHDRAWAL_REQUEST_ADDRESS: Account(nonce=2),
            CONSOLIDATION_REQUEST_ADDRESS: Account(
                balance=0, storage={code_size_slot: len(deploy_code)}
            ),
            created: Account(nonce=1, code=deploy_code, balance=endowment),
        },
    )


@pytest.mark.pre_alloc_mutable()
def test_bal_tx_change_kept_when_system_call_restores_slot(
    pre: Alloc,
    blockchain_test: BlockchainTestFiller,
) -> None:
    """
    Netting stops at the index boundary: a slot a transaction sets at
    index 1 and the consolidation system call restores at index 2 keeps
    both changes, although the block leaves it at its starting value.
    """
    caller_slot = 1
    counter_slot = 2
    alice = pre.fund_eoa()

    # The contract records its caller and counts its calls. The system
    # address is the caller slot's starting value, so Alice's transaction
    # moves it and the system call puts it back; the counter reaching two
    # is what separates that round trip from neither call running.
    pre.update_account(
        CONSOLIDATION_REQUEST_ADDRESS,
        code=Op.SSTORE(caller_slot, Op.CALLER)
        + Op.SSTORE(counter_slot, Op.ADD(Op.SLOAD(counter_slot), 1)),
        storage={caller_slot: SYSTEM_ADDRESS},
    )

    blockchain_test(
        pre=pre,
        blocks=[
            Block(
                txs=[
                    Transaction(sender=alice, to=CONSOLIDATION_REQUEST_ADDRESS)
                ],
                expected_block_access_list=BlockAccessListExpectation(
                    account_expectations={
                        CONSOLIDATION_REQUEST_ADDRESS: BalAccountExpectation(
                            storage_changes=[
                                BalStorageSlot(
                                    slot=caller_slot,
                                    slot_changes=[
                                        BalStorageChange(
                                            block_access_index=1,
                                            post_value=alice,
                                        ),
                                        BalStorageChange(
                                            block_access_index=2,
                                            post_value=SYSTEM_ADDRESS,
                                        ),
                                    ],
                                ),
                                BalStorageSlot(
                                    slot=counter_slot,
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
                            storage_reads=[],
                        ),
                        alice: BalAccountExpectation(
                            nonce_changes=[
                                BalNonceChange(
                                    block_access_index=1, post_nonce=1
                                )
                            ],
                        ),
                    }
                ),
            )
        ],
        post={
            CONSOLIDATION_REQUEST_ADDRESS: Account(
                storage={caller_slot: SYSTEM_ADDRESS, counter_slot: 2}
            ),
            alice: Account(nonce=1),
        },
    )


@pytest.mark.parametrize(
    "forwarded_share",
    [
        # Note: This is a valid test, but the check is deferred to Bogota
        # because it has no meaningful effect in Amsterdam.
        pytest.param(
            "all", id="forward_all", marks=pytest.mark.valid_from("Bogota")
        ),
        pytest.param("half", id="forward_half"),
    ],
)
@pytest.mark.pre_alloc_mutable()
def test_bal_withdrawals_and_dequeues_net_balance_at_last_index(
    pre: Alloc,
    blockchain_test: BlockchainTestFiller,
    fork: Fork,
    forwarded_share: str,
) -> None:
    """
    Withdrawals and the post-execution system calls share one block
    access index, so their balance effects net. A withdrawal credits
    each predeploy, whose own dequeue call then forwards that balance
    on: forwarding all of it records no change, forwarding half records
    the kept half.
    """
    predeploys = _system_contracts_called(
        fork, SystemCallPhase.AFTER_TRANSACTIONS
    )
    withdrawal_amount_wei = 10**9
    sink = pre.fund_eoa(amount=1)

    forwarded_value: Bytecode
    if forwarded_share == "all":
        forwarded_wei = withdrawal_amount_wei
        forwarded_value = Op.SELFBALANCE
    elif forwarded_share == "half":
        forwarded_wei = withdrawal_amount_wei // 2
        forwarded_value = Op.DIV(Op.SELFBALANCE, 2)
    else:
        raise ValueError(f"unhandled share: {forwarded_share}")
    kept_wei = withdrawal_amount_wei - forwarded_wei

    for predeploy in predeploys:
        pre.update_account(
            predeploy,
            code=Op.POP(Op.CALL(address=sink, value=forwarded_value)),
        )

    predeploy_expectation = BalAccountExpectation(
        balance_changes=(
            [BalBalanceChange(block_access_index=1, post_balance=kept_wei)]
            if kept_wei
            else []
        ),
        storage_changes=[],
        storage_reads=[],
    )
    sink_balance = 1 + forwarded_wei * len(predeploys)

    blockchain_test(
        pre=pre,
        blocks=[
            Block(
                txs=[],
                withdrawals=[
                    Withdrawal(
                        index=i,
                        validator_index=i,
                        address=predeploy,
                        amount=1,
                    )
                    for i, predeploy in enumerate(predeploys)
                ],
                expected_block_access_list=BlockAccessListExpectation(
                    account_expectations={
                        **dict.fromkeys(predeploys, predeploy_expectation),
                        sink: BalAccountExpectation(
                            balance_changes=[
                                BalBalanceChange(
                                    block_access_index=1,
                                    post_balance=sink_balance,
                                )
                            ],
                        ),
                    }
                ),
            )
        ],
        post={
            **{
                predeploy: Account(balance=kept_wei)
                for predeploy in predeploys
            },
            sink: Account(balance=sink_balance),
        },
    )


@pytest.mark.parametrize(
    "failure",
    [
        pytest.param(Op.REVERT(0, 0), id="revert"),
        pytest.param(Om.OOG, id="out_of_gas"),
    ],
)
@pytest.mark.pre_alloc_mutable()
def test_bal_pre_execution_call_failure_keeps_read_drops_write(
    pre: Alloc,
    blockchain_test: BlockchainTestFiller,
    fork: Fork,
    failure: Bytecode,
) -> None:
    """
    A pre-execution system call that fails still merges into the BAL.

    The call is unchecked, so the block stays valid and the state it
    rolled back leaves the slot behind as a read. Unreachable on
    mainnet, consensus-relevant on custom or test chains.
    """
    assert BEACON_ROOTS_ADDRESS in _system_contracts_called(
        fork, SystemCallPhase.BEFORE_TRANSACTIONS
    ), "the beacon roots contract is no longer called before transactions"

    reverted_slot = 1
    # The slot it reaches for is the only evidence the code ran, since
    # the failure throws the write itself away.
    pre.update_account(
        BEACON_ROOTS_ADDRESS,
        code=Op.SSTORE(reverted_slot, 1) + failure,
    )

    blockchain_test(
        pre=pre,
        blocks=[
            Block(
                txs=[],
                expected_block_access_list=BlockAccessListExpectation(
                    account_expectations={
                        BEACON_ROOTS_ADDRESS: BalAccountExpectation(
                            storage_reads=[reverted_slot],
                            storage_changes=[],
                        ),
                    }
                ),
            )
        ],
        post={BEACON_ROOTS_ADDRESS: Account(storage={})},
    )


@pytest.mark.parametrize(
    "phase",
    [
        # EIP-2935 and EIP-4788 let a client write the storage without
        # running the code, so this only binds clients that make the call.
        pytest.param(
            SystemCallPhase.BEFORE_TRANSACTIONS, id="before_transactions"
        ),
        pytest.param(
            SystemCallPhase.AFTER_TRANSACTIONS, id="after_transactions"
        ),
    ],
)
# Note: This is a valid test, but the check is deferred to Bogota
# because it has no meaningful effect in Amsterdam.
@pytest.mark.valid_from("Bogota")
@pytest.mark.pre_alloc_mutable()
def test_bal_balance_passed_along_system_calls(
    pre: Alloc,
    blockchain_test: BlockchainTestFiller,
    fork: Fork,
    phase: SystemCallPhase,
) -> None:
    """
    All system actions of a phase settle as one unit, not one by one.

    Each contract, in call order, hands its whole balance to the
    next. A contract paid by one step and emptied by a later one ends where
    the index began, so it is listed without a balance change.
    """
    called = _system_contracts_called(fork, phase)
    if phase == SystemCallPhase.AFTER_TRANSACTIONS:
        # Requests are made in ascending request type.
        contracts = [
            request.system_contract_address
            for request in sorted(
                fork.system_contract_request_types(),
                key=lambda request: request.type,
            )
            if request.system_contract_address in called
        ]
    else:
        contracts = [BEACON_ROOTS_ADDRESS, HISTORY_STORAGE_ADDRESS]
    assert sorted(contracts) == called

    amount = 10**9
    sink = pre.fund_eoa(amount=1)
    # `SELFDESTRUCT` moves the balance without running the receiver's code.
    for contract, receiver in zip(
        contracts, [*contracts[1:], sink], strict=True
    ):
        pre.update_account(contract, code=Op.SELFDESTRUCT(receiver))

    unchanged = contracts
    balance_changes: dict[Address, int] = {sink: 1 + amount}
    withdrawals = []
    if phase == SystemCallPhase.AFTER_TRANSACTIONS:
        block_access_index = 1
        # The withdrawal is one more step at the same index.
        withdrawals.append(
            Withdrawal(
                index=0, validator_index=0, address=contracts[0], amount=1
            )
        )
    else:
        block_access_index = 0
        pre.update_account(contracts[0], balance=amount)
        unchanged = contracts[1:]
        balance_changes[contracts[0]] = 0

    blockchain_test(
        pre=pre,
        blocks=[
            Block(
                txs=[],
                withdrawals=withdrawals,
                expected_block_access_list=BlockAccessListExpectation(
                    account_expectations={
                        **{
                            contract: BalAccountExpectation.empty()
                            for contract in unchanged
                        },
                        **{
                            address: BalAccountExpectation(
                                balance_changes=[
                                    BalBalanceChange(
                                        block_access_index=block_access_index,
                                        post_balance=balance,
                                    )
                                ],
                            )
                            for address, balance in balance_changes.items()
                        },
                    }
                ),
            )
        ],
        post={
            **{contract: Account(balance=0) for contract in contracts},
            sink: Account(balance=1 + amount),
        },
    )
