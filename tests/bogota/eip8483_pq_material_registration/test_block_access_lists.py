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
    Environment,
    FeeSystemContractRequest,
    Fork,
    Header,
    Requests,
    Transaction,
    TransactionReceipt,
    ValidatorPQRegistrationRequest,
)

from .helpers import (
    PQRequestClass,
    queue_storage,
    record_storage,
    seeded_records,
    with_both_registrations,
)
from .spec import Spec, ref_spec_8483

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
    A registration writes the tail and the record, and the system call resets
    the tail; an empty block touches only the inhibitor, head and tail slots.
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
                                request_class.inhibitor_slot,
                                request_class.queue_head_slot,
                            ],
                            storage_changes=[
                                BalStorageSlot.from_changes(
                                    request_class.queue_tail_slot,
                                    (1, 1),
                                    (2, 0),
                                ),
                                *record_changes,
                            ],
                        ),
                        Spec.LEANXMSS_VERIFIER: BalAccountExpectation.empty(),
                    }
                ),
            ),
            Block(
                header_verify=Header(requests_hash=Requests()),
                expected_block_access_list=BlockAccessListExpectation(
                    account_expectations={
                        predeploy: BalAccountExpectation(
                            storage_reads=request_class.header_slots(),
                            storage_changes=[],
                        ),
                        Spec.LEANXMSS_VERIFIER: None,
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
@pytest.mark.parametrize(
    "gas_limit_offset",
    [
        pytest.param(0, id="at_cap"),
        pytest.param(-1, id="below_cap", marks=pytest.mark.exception_test),
    ],
)
def test_bal_dequeues_at_item_cap(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
    fork: Fork,
    gas_limit_offset: int,
) -> None:
    """
    The slots a system call reads to dequeue count as items of the block
    access list, though they pay no block gas. A block that only dequeues
    from both predeploys is valid when its gas limit allows exactly its
    items, and invalid with one gas less.
    """
    request_classes: list[type[FeeSystemContractRequest]] = [
        ValidatorPQRegistrationRequest,
        BuilderPQRegistrationRequest,
    ]
    records_per_contract = 4
    records: list[FeeSystemContractRequest] = []
    read_slots = 0
    account_expectations = {}
    for request_class in request_classes:
        queued = seeded_records(request_class, records_per_contract)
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
        # Every block built on genesis dequeues the seeded records and hits
        # the same access list cap, so no child block can run above the
        # rejected one.
        sync_block=gas_limit_offset == 0,
    )


@with_both_registrations
@pytest.mark.parametrize(
    "case",
    ["insufficient_fee", "wrong_size", "invalid_proof"],
)
def test_bal_rejected_registration_verifier_access(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
    request_class: PQRequestClass,
    case: str,
) -> None:
    """
    A registration rejected before proof verification does not touch the
    standalone verifier in the block access list; an invalid proof reaches
    the verifier and records an empty access entry for it.
    """
    predeploy = request_class.system_contract_address
    fee = request_class.fixed_fee
    valid_data = request_class.from_index(1).calldata

    if case == "insufficient_fee":
        calldata = valid_data
        value = fee - 1
        verifier_bal: BalAccountExpectation | None = None
    elif case == "wrong_size":
        calldata = valid_data[:-1]
        value = fee
        verifier_bal = None
    elif case == "invalid_proof":
        calldata = valid_data[:-1] + bytes([valid_data[-1] ^ 1])
        value = fee
        verifier_bal = BalAccountExpectation.empty()
    else:
        raise ValueError(f"unknown case {case}")

    blockchain_test(
        pre=pre,
        blocks=[
            Block(
                txs=[
                    Transaction(
                        sender=pre.fund_eoa(),
                        to=predeploy,
                        value=value,
                        data=calldata,
                        expected_receipt=TransactionReceipt(status=0, logs=[]),
                    )
                ],
                header_verify=Header(requests_hash=Requests()),
                expected_block_access_list=BlockAccessListExpectation(
                    account_expectations={
                        predeploy: BalAccountExpectation(
                            balance_changes=[],
                            storage_changes=[],
                        ),
                        Spec.LEANXMSS_VERIFIER: verifier_bal,
                    }
                ),
            )
        ],
        post={predeploy: Account(balance=0, storage={})},
    )


def test_bal_consolidation(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
) -> None:
    """
    A 128-byte validator consolidation writes the tail and all five record
    slots without touching the standalone verifier in the block access list,
    and a 2,394-byte registration with a zero consolidation prefix also
    reverts before touching the verifier.
    """
    request_class = ValidatorPQRegistrationRequest
    predeploy = request_class.system_contract_address
    fee = request_class.fixed_fee
    consolidation = request_class.consolidation_from_index(0).copy(fee=fee)
    sender = pre.fund_eoa()
    record = consolidation.with_source_address(sender)
    record_changes = [
        BalStorageSlot.from_changes(slot, (1, value))
        for slot, value in record_storage(record, 0).items()
    ]
    assert all(change.slot_changes[0].post_value for change in record_changes)

    zero_prefix_reg = request_class.from_index(1)
    zero_prefix_data = (
        bytes(zero_prefix_reg.validator_pubkey)
        + bytes(32)
        + bytes(zero_prefix_reg.pq_data)[32:]
        + bytes(zero_prefix_reg.sweep_threshold)
        + bytes(zero_prefix_reg.signature or b"")
    )
    assert len(zero_prefix_data) == len(zero_prefix_reg.calldata)

    blockchain_test(
        pre=pre,
        blocks=[
            Block(
                txs=[
                    Transaction(
                        sender=sender,
                        to=predeploy,
                        value=fee,
                        data=consolidation.calldata,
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
                                    block_access_index=1, post_balance=fee
                                )
                            ],
                            storage_reads=[
                                request_class.inhibitor_slot,
                                request_class.queue_head_slot,
                            ],
                            storage_changes=[
                                BalStorageSlot.from_changes(
                                    request_class.queue_tail_slot,
                                    (1, 1),
                                    (2, 0),
                                ),
                                *record_changes,
                            ],
                        ),
                        Spec.LEANXMSS_VERIFIER: None,
                    }
                ),
            ),
            Block(
                txs=[
                    Transaction(
                        sender=sender,
                        to=predeploy,
                        value=fee,
                        data=zero_prefix_data,
                        expected_receipt=TransactionReceipt(status=0, logs=[]),
                    )
                ],
                header_verify=Header(requests_hash=Requests()),
                expected_block_access_list=BlockAccessListExpectation(
                    account_expectations={
                        predeploy: BalAccountExpectation(
                            balance_changes=[],
                            storage_changes=[],
                        ),
                        Spec.LEANXMSS_VERIFIER: None,
                    }
                ),
            ),
        ],
        post={
            predeploy: Account(balance=fee, storage=record_storage(record, 0))
        },
    )
