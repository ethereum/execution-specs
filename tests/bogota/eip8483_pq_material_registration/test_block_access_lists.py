"""
Block access list tests for
[EIP-8483: Post-Quantum Material Registration](https://eips.ethereum.org/EIPS/eip-8483).
"""

import pytest
from execution_testing import (
    Account,
    Alloc,
    BalAccountExpectation,
    BalBalanceChange,
    BalNonceChange,
    BalStorageSlot,
    Block,
    BlockAccessListExpectation,
    BlockchainTestFiller,
    BlockException,
    BuilderPQRegistrationRequest,
    EIPChecklist,
    Environment,
    FeeSystemContractRequest,
    Fork,
    Header,
    Requests,
    Transaction,
    ValidatorPQRegistrationRequest,
    Withdrawal,
)

from .helpers import (
    queue_storage,
    record_storage,
    seeded_records,
    with_both_registrations,
)
from .spec import ref_spec_8483

REFERENCE_SPEC_GIT_PATH = ref_spec_8483.git_path
REFERENCE_SPEC_VERSION = ref_spec_8483.version

pytestmark = [
    pytest.mark.valid_from("Bogota"),
    pytest.mark.execute(
        pytest.mark.skip(reason="Assumes the predeploys' genesis state")
    ),
]


@with_both_registrations
def test_bal_registration(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
    request_class: type[FeeSystemContractRequest],
) -> None:
    """
    A registration writes the count, the tail and the record, and the system
    call resets the count and the tail.
    """
    predeploy = request_class.system_contract_address
    # Index 1 gives a validator a nonzero last word, so every record slot
    # changes.
    request = request_class.from_index(1).copy(fee=request_class.get_fee(0))
    sender = pre.fund_eoa()
    record = request.with_source_address(sender)
    record_changes = [
        BalStorageSlot.from_changes(slot, (1, value))
        for slot, value in record_storage(record, 0).items()
    ]
    assert all(change.slot_changes[0].post_value for change in record_changes)

    blockchain_test(
        pre=pre,
        blocks=[
            Block(
                txs=[
                    Transaction(
                        sender=sender,
                        to=predeploy,
                        value=request.value,
                        data=request.calldata,
                    )
                ],
                header_verify=Header(requests_hash=Requests(record)),
                expected_block_access_list=BlockAccessListExpectation(
                    account_expectations={
                        sender: BalAccountExpectation(
                            nonce_changes=[
                                BalNonceChange(
                                    block_access_index=1, post_nonce=1
                                )
                            ],
                        ),
                        predeploy: BalAccountExpectation(
                            balance_changes=[
                                BalBalanceChange(
                                    block_access_index=1,
                                    post_balance=request.value,
                                )
                            ],
                            storage_reads=[
                                request_class.excess_slot,
                                request_class.queue_head_slot,
                            ],
                            storage_changes=[
                                BalStorageSlot.from_changes(
                                    request_class.count_slot, (1, 1), (2, 0)
                                ),
                                BalStorageSlot.from_changes(
                                    request_class.queue_tail_slot,
                                    (1, 1),
                                    (2, 0),
                                ),
                                *record_changes,
                            ],
                        ),
                    }
                ),
            ),
            Block(
                header_verify=Header(requests_hash=Requests()),
                expected_block_access_list=BlockAccessListExpectation(
                    account_expectations={
                        predeploy: BalAccountExpectation(
                            storage_reads=[
                                request_class.excess_slot,
                                request_class.count_slot,
                                request_class.queue_head_slot,
                                request_class.queue_tail_slot,
                            ],
                            storage_changes=[],
                        ),
                    }
                ),
            ),
        ],
        post={
            predeploy: Account(
                balance=request.value, storage=record_storage(record, 0)
            )
        },
    )


@pytest.mark.pre_alloc_mutable
def test_bal_full_dequeue_at_minimum_gas_limit(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
    fork: Fork,
) -> None:
    """
    The slots a system call reads to dequeue count as items of the block
    access list, though they pay no block gas. A block that only dequeues
    a full block's worth from both predeploys is valid at the minimum gas
    limit: the items the cap allows on top of those the gas limit pays for
    hold every item of the dequeues.
    """
    request_classes: list[type[FeeSystemContractRequest]] = [
        ValidatorPQRegistrationRequest,
        BuilderPQRegistrationRequest,
    ]
    records: list[FeeSystemContractRequest] = []
    read_slots = 0
    account_expectations = {}
    for request_class in request_classes:
        queued = seeded_records(request_class, request_class.max_per_block)
        pre.update_account(
            request_class.system_contract_address,
            storage=queue_storage(queued),
        )
        records += queued
        slots = request_class.record_slots(0, len(queued))
        read_slots += len(slots)
        account_expectations[request_class.system_contract_address] = (
            BalAccountExpectation(
                storage_reads=slots,
                # The dequeue empties the queue, which resets its tail.
                storage_changes=[
                    BalStorageSlot.from_changes(
                        request_class.queue_tail_slot, (1, 0)
                    )
                ],
            )
        )
    items = fork.empty_block_bal_item_count() + read_slots
    gas_limit = fork.minimum_block_gas_limit()
    # The premise: the gas limit alone pays for only a few of the items.
    assert items > gas_limit // fork.gas_costs().BLOCK_ACCESS_LIST_ITEM
    assert items <= fork.block_access_list_item_limit(gas_limit)

    blockchain_test(
        pre=pre,
        blocks=[
            Block(
                header_verify=Header(requests_hash=Requests(*records)),
                expected_block_access_list=BlockAccessListExpectation(
                    account_expectations=account_expectations
                ),
            )
        ],
        post={},
        genesis_environment=Environment(gas_limit=gas_limit),
    )


@EIPChecklist.BlockLevelConstraint.Test.Boundary.Under()
@EIPChecklist.BlockLevelConstraint.Test.Boundary.Exact()
@EIPChecklist.BlockLevelConstraint.Test.Boundary.Over()
@EIPChecklist.BlockLevelConstraint.Test.Content.Withdrawals()
@pytest.mark.parametrize(
    "items_over_cap",
    [
        pytest.param(-1, id="under_cap"),
        pytest.param(0, id="at_cap"),
        pytest.param(1, id="over_cap", marks=pytest.mark.exception_test),
    ],
)
def test_bal_item_cap(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
    fork: Fork,
    items_over_cap: int,
) -> None:
    """
    The block access list may hold `BAL_SYSTEM_ITEMS` items on top of those
    the block gas limit pays for, and no more. Withdrawals pay no gas and
    each adds one item, so they fill an empty block exactly to the cap, and
    one more makes the block invalid.
    """
    gas_limit = fork.minimum_block_gas_limit()
    withdrawal_count = (
        fork.block_access_list_item_limit(gas_limit)
        - fork.empty_block_bal_item_count()
        + items_over_cap
    )
    blockchain_test(
        pre=pre,
        blocks=[
            Block(
                withdrawals=[
                    Withdrawal(
                        index=i,
                        validator_index=0,
                        address=pre.nonexistent_account(),
                        amount=0,
                    )
                    for i in range(withdrawal_count)
                ],
                exception=(
                    BlockException.BLOCK_ACCESS_LIST_GAS_LIMIT_EXCEEDED
                    if items_over_cap > 0
                    else None
                ),
            )
        ],
        post={},
        genesis_environment=Environment(gas_limit=gas_limit),
    )
