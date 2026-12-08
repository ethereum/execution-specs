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
    BalStorageChange,
    BalStorageSlot,
    Block,
    BlockAccessListExpectation,
    BlockchainTestFiller,
    BlockException,
    Environment,
    FeeSystemContractRequest,
    Fork,
    Header,
    PQBuilderRegistrationRequest,
    PQValidatorRegistrationRequest,
    Requests,
    Transaction,
    TransactionReceipt,
)

from .helpers import (
    PQRequestClass,
    queue_storage,
    record_storage,
    seeded_records,
    stale_count,
    with_both_registrations,
)
from .spec import PROOFS_OF_POSSESSION, Spec, ref_spec_8483

REFERENCE_SPEC_GIT_PATH = ref_spec_8483.git_path
REFERENCE_SPEC_VERSION = ref_spec_8483.version

pytestmark = [
    pytest.mark.valid_from("Bogota"),
    pytest.mark.execute(
        pytest.mark.skip(reason="Assumes the predeploys' genesis state")
    ),
]


def slot_changes(slot: int, *changes: tuple[int, int]) -> BalStorageSlot:
    """Return `(block_access_index, post_value)` changes for one slot."""
    return BalStorageSlot(
        slot=slot,
        slot_changes=[
            BalStorageChange(block_access_index=index, post_value=value)
            for index, value in changes
        ],
    )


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
        slot_changes(slot, (1, value))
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
                                slot_changes(
                                    request_class.count_slot, (1, 1), (2, 0)
                                ),
                                slot_changes(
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


@with_both_registrations
def test_bal_rejected_registration(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
    fork: Fork,
    request_class: PQRequestClass,
) -> None:
    """
    A registration whose proof doesn't verify reverts, so the predeploy's
    entry in the block access list has no change and no slot of a record.
    Its sender pays the floor of the calldata.
    """
    predeploy = request_class.system_contract_address
    request = request_class.from_proof(PROOFS_OF_POSSESSION.wrong_leaf).copy(
        fee=request_class.get_fee(0)
    )
    sender = pre.fund_eoa()
    # A request that reverts uses less gas than the floor of its calldata,
    # which no registration that is queued does.
    floor = fork.transaction_data_floor_cost_calculator()(
        data=request.calldata, sends_value=True
    )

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
                        expected_receipt=TransactionReceipt(gas_used=floor),
                    )
                ],
                header_verify=Header(requests_hash=Requests()),
                expected_block_access_list=BlockAccessListExpectation(
                    account_expectations={
                        predeploy: BalAccountExpectation(
                            balance_changes=[],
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
        # The reverted call returned the fee and wrote nothing.
        post={predeploy: Account(balance=0, storage={})},
    )


@pytest.mark.pre_alloc_mutable
@with_both_registrations
def test_bal_first_system_call(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
    request_class: type[FeeSystemContractRequest],
) -> None:
    """
    The first system call finds `EXCESS_PRE_FORK` in the excess slot and a
    count that nothing reset, and its entry in the block access list has
    both changing to zero.
    """
    predeploy = request_class.system_contract_address
    pre.update_account(
        predeploy,
        storage={
            request_class.excess_slot: Spec.EXCESS_PRE_FORK,
            request_class.count_slot: stale_count(request_class),
        },
    )

    blockchain_test(
        pre=pre,
        blocks=[
            Block(
                header_verify=Header(requests_hash=Requests()),
                expected_block_access_list=BlockAccessListExpectation(
                    account_expectations={
                        predeploy: BalAccountExpectation(
                            storage_reads=[
                                request_class.queue_head_slot,
                                request_class.queue_tail_slot,
                            ],
                            storage_changes=[
                                slot_changes(
                                    request_class.excess_slot, (1, 0)
                                ),
                                slot_changes(request_class.count_slot, (1, 0)),
                            ],
                        ),
                    }
                ),
            ),
        ],
        post={predeploy: Account(storage={})},
    )


@pytest.mark.pre_alloc_mutable
@pytest.mark.parametrize(
    "gas_limit_offset",
    [
        pytest.param(0, id="at_cap"),
        pytest.param(-1, id="below_cap", marks=pytest.mark.exception_test),
    ],
)
def test_bal_full_dequeues_at_item_cap(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
    fork: Fork,
    gas_limit_offset: int,
) -> None:
    """
    The slots a system call reads to dequeue count as items of the block
    access list, though they pay no block gas. A block that only dequeues
    the maximum from both predeploys is valid when its gas limit allows
    exactly its items, and invalid with one gas less.
    """
    request_classes: list[type[FeeSystemContractRequest]] = [
        PQValidatorRegistrationRequest,
        PQBuilderRegistrationRequest,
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
                    slot_changes(request_class.queue_tail_slot, (1, 0))
                ],
            )
        )
    items = fork.empty_block_bal_item_count() + read_slots
    gas_limit = (
        items * fork.gas_costs().BLOCK_ACCESS_LIST_ITEM + gas_limit_offset
    )

    if gas_limit_offset == 0:
        block = Block(
            header_verify=Header(requests_hash=Requests(*records)),
            expected_block_access_list=BlockAccessListExpectation(
                account_expectations=account_expectations
            ),
        )
    elif gas_limit_offset == -1:
        block = Block(
            exception=BlockException.BLOCK_ACCESS_LIST_GAS_LIMIT_EXCEEDED
        )
    else:
        raise ValueError(f"unhandled gas limit offset {gas_limit_offset}")

    blockchain_test(
        pre=pre,
        blocks=[block],
        post={},
        genesis_environment=Environment(gas_limit=gas_limit),
    )
