"""
Block access list tests for
[EIP-8483: Post-Quantum Material Registration](https://eips.ethereum.org/EIPS/eip-8483).
"""

import pytest
from execution_testing import (
    Account,
    Alloc,
    BalAccountAbsentValues,
    BalAccountExpectation,
    BalNonceChange,
    BalStorageSlot,
    Block,
    BlockAccessListExpectation,
    BlockchainTestFiller,
    BlockException,
    BuilderPQRegistrationRequest,
    EIPChecklist,
    Environment,
    Fork,
    Header,
    Macros,
    QueuedSystemContractRequest,
    Requests,
    Transaction,
    TransactionReceipt,
    ValidatorPQRegistrationRequest,
    Withdrawal,
)

from .helpers import (
    PQRequestClass,
    cross_role_calldata,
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
    request_class: type[QueuedSystemContractRequest],
) -> None:
    """
    A registration writes the tail and the record, and the system call resets
    the tail; an empty block touches only the inhibitor, head and tail slots.
    """
    predeploy = request_class.system_contract_address
    # Index 1 gives a validator a nonzero last word, so every record slot
    # changes.
    request = request_class.from_index(1)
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
                        value=0,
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
                            balance_changes=[],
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
                            absent_values=BalAccountAbsentValues(
                                storage_reads=[1]
                            ),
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
                            absent_values=BalAccountAbsentValues(
                                storage_reads=[1]
                            ),
                        ),
                        Spec.LEANXMSS_VERIFIER: None,
                    }
                ),
            ),
        ],
        post={
            predeploy: Account(balance=0, storage=record_storage(record, 0))
        },
    )


@pytest.mark.pre_alloc_mutable
@with_both_registrations
def test_bal_unused_slot_one_preserved(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
    request_class: PQRequestClass,
) -> None:
    """
    Storage slot 1 (unused after fee removal) is neither read nor modified by
    a registration or by an end-of-block system call: a non-zero sentinel
    seeded in slot 1 stays absent from BAL reads/changes and survives intact.
    """
    predeploy = request_class.system_contract_address
    sentinel = 0xDEAD
    pre.update_account(predeploy, storage={1: sentinel})
    request = request_class.from_index(1)
    sender = pre.fund_eoa()
    record = request.with_source_address(sender)

    blockchain_test(
        pre=pre,
        blocks=[
            Block(
                txs=[
                    Transaction(
                        sender=sender,
                        to=predeploy,
                        value=0,
                        data=request.calldata,
                    )
                ],
                header_verify=Header(requests_hash=Requests(record)),
                expected_block_access_list=BlockAccessListExpectation(
                    account_expectations={
                        predeploy: BalAccountExpectation(
                            absent_values=BalAccountAbsentValues(
                                storage_reads=[1],
                            ),
                        )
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
                            absent_values=BalAccountAbsentValues(
                                storage_reads=[1],
                            ),
                        )
                    }
                ),
            ),
        ],
        post={
            predeploy: Account(
                balance=0,
                storage={1: sentinel} | record_storage(record, 0),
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
    request_classes: list[type[QueuedSystemContractRequest]] = [
        ValidatorPQRegistrationRequest,
        BuilderPQRegistrationRequest,
    ]
    records: list[QueuedSystemContractRequest] = []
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


@pytest.mark.pre_alloc_mutable
def test_bal_full_dequeue_after_full_gas_block(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
    fork: Fork,
) -> None:
    """
    A block whose transactions consume the entire block gas limit must still
    drain full `max_per_block` backlogs from both EIP-8483 predeploys: early
    BAL feasibility checks must not reject unpaid post-execution system-call
    storage reads.
    """
    request_classes: list[type[QueuedSystemContractRequest]] = [
        ValidatorPQRegistrationRequest,
        BuilderPQRegistrationRequest,
    ]
    # Pick a block gas limit well above intrinsic tx cost whose gas-paid BAL
    # allowance is far below the 9,216 slots read by both full PQ dequeues.
    gas_limit = 500_000
    tx_gas_cap = fork.transaction_gas_limit_cap()
    assert tx_gas_cap is None or gas_limit <= tx_gas_cap

    burner = pre.deploy_contract(code=Macros.OOG)
    sender = pre.fund_eoa()
    burn_tx = Transaction(sender=sender, to=burner, gas_limit=gas_limit)
    system_call_index = 2

    records: list[QueuedSystemContractRequest] = []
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
                storage_changes=[
                    BalStorageSlot.from_changes(
                        request_class.queue_tail_slot,
                        (system_call_index, 0),
                    )
                ],
            )
        )
    # 3 extra BAL accounts from the burn tx: sender, burner, coinbase.
    items = fork.empty_block_bal_item_count() + 3 + read_slots
    assert items > gas_limit // fork.gas_costs().BLOCK_ACCESS_LIST_ITEM
    assert items <= fork.block_access_list_item_limit(gas_limit)

    blockchain_test(
        pre=pre,
        blocks=[
            Block(
                txs=[burn_tx],
                header_verify=Header(
                    gas_used=gas_limit,
                    requests_hash=Requests(*records),
                ),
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


@with_both_registrations
@pytest.mark.parametrize(
    "case",
    [
        "nonzero_value",
        "empty_calldata",
        "wrong_size",
        "invalid_proof",
        "cross_role_proof",
    ],
)
def test_bal_rejected_registration_verifier_access(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
    request_class: PQRequestClass,
    case: str,
) -> None:
    """
    A registration rejected before proof verification does not touch the
    standalone verifier in the block access list; an invalid proof or a
    cross-role proof reaches the verifier and records an empty access entry
    for it.
    """
    predeploy = request_class.system_contract_address
    valid_data = request_class.from_index(1).calldata

    if case == "nonzero_value":
        calldata = valid_data
        value = 1
        verifier_bal: BalAccountExpectation | None = None
    elif case == "empty_calldata":
        calldata = b""
        value = 0
        verifier_bal = None
    elif case == "wrong_size":
        calldata = valid_data[:-1]
        value = 0
        verifier_bal = None
    elif case == "invalid_proof":
        calldata = valid_data[:-1] + bytes([valid_data[-1] ^ 1])
        value = 0
        verifier_bal = BalAccountExpectation.empty()
    elif case == "cross_role_proof":
        calldata = cross_role_calldata(request_class, index=1)
        value = 0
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
    consolidation = request_class.consolidation_from_index(0)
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
        + zero_prefix_reg.sweep_threshold.to_bytes(2, "big")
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
                        value=0,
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
                            balance_changes=[],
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
                        value=0,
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
            predeploy: Account(balance=0, storage=record_storage(record, 0))
        },
    )
