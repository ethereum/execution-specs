"""
Tests for
[EIP-8588: Disable Post-Quantum Material Registration](https://eips.ethereum.org/EIPS/eip-8588).
"""

import pytest
from execution_testing import (
    Account,
    Alloc,
    BalAccountExpectation,
    BalStorageSlot,
    Block,
    BlockAccessListExpectation,
    BlockchainTestFiller,
    BlockException,
    Bytecode,
    Conditional,
    Environment,
    Header,
    Op,
    Requests,
    Transaction,
    TransactionReceipt,
)

from ..eip8483_pq_material_registration.helpers import (
    PQ_REQUEST_CLASSES,
    PQRequestClass,
    RelayCall,
    deploy_relay,
    queue_storage,
    record_storage,
    registration_logs,
    seeded_records,
    with_both_registrations,
)
from ..eip8483_pq_material_registration.spec import Spec as Spec8483
from .spec import Spec, ref_spec_8588

REFERENCE_SPEC_GIT_PATH = ref_spec_8588.git_path
REFERENCE_SPEC_VERSION = ref_spec_8588.version

pytestmark = [
    pytest.mark.valid_from("EIP8588"),
    pytest.mark.pre_alloc_mutable,
    pytest.mark.execute(
        pytest.mark.skip(reason="Needs blocks around a fixed timestamp")
    ),
]

DISABLE_TIMESTAMP = Spec.PQ_REGISTRATION_DISABLE_TIMESTAMP


@with_both_registrations
@pytest.mark.parametrize(
    "disabling_timestamp",
    [
        pytest.param(DISABLE_TIMESTAMP, id="at_timestamp"),
        pytest.param(DISABLE_TIMESTAMP + 1, id="past_timestamp"),
    ],
)
@pytest.mark.eels_base_coverage
def test_disabling_block(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
    request_class: PQRequestClass,
    disabling_timestamp: int,
) -> None:
    """
    The parent of the disabling block queues and dequeues a registration.
    The disabling block sets the inhibitor before its transactions, so the
    same registration reverts, and neither it nor a later block calls the
    predeploy again.
    """
    predeploy = request_class.system_contract_address
    request = request_class.from_index(0)
    accepted_relay, accepted = deploy_relay(
        pre, predeploy, RelayCall(request.calldata, 0, success=True)
    )
    rejected_relay, rejected = deploy_relay(
        pre, predeploy, RelayCall(request.calldata, 0, success=False)
    )
    record = request.with_source_address(accepted_relay)
    sender = pre.fund_eoa()
    accepted_tx = Transaction(
        sender=sender,
        to=accepted_relay,
        data=accepted.calldata,
        expected_receipt=TransactionReceipt(
            logs=registration_logs(predeploy, record)
        ),
    )
    rejected_txs = [
        Transaction(
            sender=sender,
            to=rejected_relay,
            data=rejected.calldata,
            expected_receipt=TransactionReceipt(logs=[]),
        )
        for _ in range(2)
    ]

    blockchain_test(
        pre=pre,
        blocks=[
            Block(
                timestamp=DISABLE_TIMESTAMP - 1,
                txs=[accepted_tx],
                header_verify=Header(requests_hash=Requests(record)),
            ),
            Block(
                timestamp=disabling_timestamp,
                txs=[rejected_txs[0]],
                header_verify=Header(requests_hash=Requests()),
                # Only the disabling call writes, at index 0, and no
                # dequeue reads the head and tail of the queue.
                expected_block_access_list=BlockAccessListExpectation(
                    account_expectations={
                        predeploy: BalAccountExpectation(
                            storage_changes=[
                                BalStorageSlot.from_changes(
                                    request_class.inhibitor_slot,
                                    (0, Spec8483.INHIBITOR),
                                )
                            ],
                            storage_reads=[],
                        ),
                        Spec8483.LEANXMSS_VERIFIER: None,
                    }
                ),
            ),
            Block(
                timestamp=disabling_timestamp + 1,
                txs=[rejected_txs[1]],
                header_verify=Header(requests_hash=Requests()),
                # Only the registration reads the inhibitor.
                expected_block_access_list=BlockAccessListExpectation(
                    account_expectations={
                        predeploy: BalAccountExpectation(
                            storage_changes=[],
                            storage_reads=[request_class.inhibitor_slot],
                        ),
                    }
                ),
            ),
            Block(
                header_verify=Header(requests_hash=Requests()),
                expected_block_access_list=BlockAccessListExpectation(
                    account_expectations={
                        cls.system_contract_address: None
                        for cls in PQ_REQUEST_CLASSES
                    }
                ),
            ),
        ],
        post={
            accepted_relay: Account(storage=accepted.storage),
            rejected_relay: Account(storage=rejected.storage),
            # The dequeue leaves the record's slots behind.
            predeploy: Account(
                storage={
                    request_class.inhibitor_slot: Spec8483.INHIBITOR,
                    **record_storage(record, 0),
                },
            ),
        },
    )


@with_both_registrations
def test_queue_left_in_place(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
    request_class: PQRequestClass,
) -> None:
    """
    Requests that are still queued at the disabling block are not dequeued,
    in that block or later, and stay in the predeploy's storage.
    """
    predeploy = request_class.system_contract_address
    queue = queue_storage(seeded_records(request_class, 2), head=1)
    pre.update_account(predeploy, storage=queue)

    blockchain_test(
        pre=pre,
        blocks=[
            Block(
                timestamp=DISABLE_TIMESTAMP,
                header_verify=Header(requests_hash=Requests()),
            ),
            Block(header_verify=Header(requests_hash=Requests())),
        ],
        post={
            predeploy: Account(
                storage={
                    request_class.inhibitor_slot: Spec8483.INHIBITOR,
                    **queue,
                },
            ),
        },
    )


@with_both_registrations
@pytest.mark.parametrize(
    "code,exception",
    [
        pytest.param(
            Bytecode(), BlockException.SYSTEM_CONTRACT_EMPTY, id="no_code"
        ),
        pytest.param(
            # The dequeue, a call with no calldata, would succeed.
            Conditional(condition=Op.CALLDATASIZE, if_true=Op.REVERT(0, 0)),
            BlockException.SYSTEM_CONTRACT_CALL_FAILED,
            id="call_reverts",
        ),
    ],
)
@pytest.mark.exception_test
def test_disabling_call_fails(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
    request_class: PQRequestClass,
    code: Bytecode,
    exception: BlockException,
) -> None:
    """
    The disabling block is invalid if a predeploy has no code or its
    disabling call fails.
    """
    pre[request_class.system_contract_address] = Account(code=code, nonce=1)

    blockchain_test(
        pre=pre,
        blocks=[Block(timestamp=DISABLE_TIMESTAMP, exception=exception)],
        post={},
        # A predeploy without code fails the system calls of every child of
        # genesis, so no sync block can follow.
        sync_block=len(code) > 0,
    )


def test_no_calls_after_late_genesis(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
) -> None:
    """
    No block is the disabling block if genesis is at the disable timestamp:
    the predeploys are never called, so blocks are valid without their code.
    """
    predeploys = [cls.system_contract_address for cls in PQ_REQUEST_CLASSES]
    for predeploy in predeploys:
        pre[predeploy] = Account(nonce=1)

    blockchain_test(
        pre=pre,
        genesis_environment=Environment(timestamp=DISABLE_TIMESTAMP),
        blocks=[
            Block(
                header_verify=Header(requests_hash=Requests()),
                expected_block_access_list=BlockAccessListExpectation(
                    account_expectations=dict.fromkeys(predeploys)
                ),
            )
        ],
        post={},
    )
