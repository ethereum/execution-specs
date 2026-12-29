"""
Fork-transition tests for
[EIP-8483: Post-Quantum Material Registration](https://eips.ethereum.org/EIPS/eip-8483).
"""

from collections.abc import Sequence

import pytest
from execution_testing import (
    EOA,
    Account,
    Address,
    Alloc,
    BalAccountExpectation,
    BalStorageSlot,
    Block,
    BlockAccessListExpectation,
    BlockchainTestFiller,
    BlockException,
    BuilderPQRegistrationRequest,
    EIPChecklist,
    Environment,
    FactoryDeployment,
    Fork,
    Header,
    QueuedSystemContractRequest,
    Requests,
    SystemContractInteractionTransaction,
    Transaction,
    TransactionReceipt,
    TransitionFork,
    ValidatorPQRegistrationRequest,
    Withdrawal,
    compute_create2_address,
)

from .helpers import (
    REJECTED_ETH_VALUES,
    PQRequestClass,
    RelayCall,
    deploy_relay,
    factory_deployment_path,
    leanxmss_verifier_factory_deployment_path,
    record_storage,
    relay,
)
from .spec import Spec, ref_spec_8483

REFERENCE_SPEC_GIT_PATH = ref_spec_8483.git_path
REFERENCE_SPEC_VERSION = ref_spec_8483.version

REQUEST_CLASSES: list[PQRequestClass] = [
    ValidatorPQRegistrationRequest,
    BuilderPQRegistrationRequest,
]


@pytest.mark.valid_at_transition_to("EIP8483")
@pytest.mark.pre_alloc_mutable
@EIPChecklist.SystemContract.Test.ForkTransition.CallBeforeFork()
@EIPChecklist.SystemContract.Test.ValueTransfer.NoFee()
@EIPChecklist.SystemContract.Test.InputLengths.Zero()
def test_registrations_during_fork(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
    fork: TransitionFork,
) -> None:
    """
    Deploy the standalone leanXMSS verifier and both registration predeploys
    through the EIP-7997 factory before the fork and verify that all three
    constructors write no storage, pre-fork zero-value registrations and
    consolidations queue while empty calldata and non-zero value revert, the
    fork block dequeues them, and post-fork zero-value registrations continue.
    """
    genesis_predeploys = Alloc.model_validate(
        fork.transitions_to().pre_allocation_blockchain()
    )
    deployer = pre.fund_eoa()
    del pre[Spec.LEANXMSS_VERIFIER]
    verifier_deployment = FactoryDeployment.model_validate_json(
        leanxmss_verifier_factory_deployment_path().read_text()
    )
    assert Spec.LEANXMSS_VERIFIER == compute_create2_address(
        verifier_deployment.factory,
        verifier_deployment.salt,
        verifier_deployment.initcode,
    ), "the fork's verifier address is not the one of this init code"
    deployments: list[Transaction] = [
        verifier_deployment.deploy_transaction(deployer)
    ]
    senders: dict[type[QueuedSystemContractRequest], EOA] = {}
    registrations: dict[
        type[QueuedSystemContractRequest],
        Sequence[QueuedSystemContractRequest],
    ] = {}
    for request_class in REQUEST_CLASSES:
        del pre[request_class.system_contract_address]
        deployment = FactoryDeployment.model_validate_json(
            factory_deployment_path(request_class).read_text()
        )
        assert (
            request_class.system_contract_address
            == compute_create2_address(
                deployment.factory, deployment.salt, deployment.initcode
            )
        ), "the fork's address is not the one of this init code"
        deployments.append(deployment.deploy_transaction(deployer))
        senders[request_class] = pre.fund_eoa()
        # Include a pre-fork validator consolidation at index 1 so the fork
        # block dequeues both pre-fork registrations and consolidations.
        registrations[request_class] = [
            (
                request_class.consolidation_from_index(i)
                if request_class is ValidatorPQRegistrationRequest and i == 1
                else request_class.from_index(i)
            ).with_source_address(senders[request_class])
            for i in range(4)
        ]

    def registration_transactions(index: int) -> list[Transaction]:
        return [
            tx
            for request_class in REQUEST_CLASSES
            for tx in SystemContractInteractionTransaction(
                sender_account=senders[request_class],
                requests=[registrations[request_class][index]],
            ).transactions()
        ]

    # Empty calldata and non-zero value calls revert before, on, and after
    # activation.
    rejected_sender = pre.fund_eoa()

    def empty_calldata_transactions() -> list[Transaction]:
        return [
            Transaction(
                sender=rejected_sender,
                to=request_class.system_contract_address,
                value=0,
                data=b"",
                expected_receipt=TransactionReceipt(status=0, logs=[]),
            )
            for request_class in REQUEST_CLASSES
        ]

    def nonzero_value_transactions() -> list[Transaction]:
        return [
            Transaction(
                sender=rejected_sender,
                to=request_class.system_contract_address,
                value=value,
                data=request_class.from_index(4).calldata,
                expected_receipt=TransactionReceipt(status=0, logs=[]),
            )
            for request_class in REQUEST_CLASSES
            for value in REJECTED_ETH_VALUES
        ]

    # Fork block has empty-calldata, non-zero value, and registration txs.
    # Rejected non-zero value txs precede the registrations and touch no
    # storage on the predeploys.
    reg_start = (
        len(REQUEST_CLASSES)
        + len(REJECTED_ETH_VALUES) * len(REQUEST_CLASSES)
        + 1
    )
    fork_sys_idx = reg_start + len(REQUEST_CLASSES)
    fork_block_bal = BlockAccessListExpectation(
        account_expectations={
            Spec.LEANXMSS_VERIFIER: BalAccountExpectation.empty(),
            **{
                request_class.system_contract_address: BalAccountExpectation(
                    balance_changes=[],
                    storage_reads=[
                        request_class.inhibitor_slot,
                        request_class.queue_head_slot,
                    ],
                    storage_changes=[
                        BalStorageSlot.from_changes(
                            request_class.queue_tail_slot,
                            (reg_start + idx, 3),
                            (fork_sys_idx, 0),
                        ),
                    ],
                )
                for idx, request_class in enumerate(REQUEST_CLASSES)
            },
        }
    )

    # All three constructors write no storage, leaving the verifier stateless
    # and both queues enabled from deployment.
    deployment_bal = BlockAccessListExpectation(
        account_expectations={
            Spec.LEANXMSS_VERIFIER: BalAccountExpectation(storage_changes=[]),
            **{
                request_class.system_contract_address: BalAccountExpectation(
                    storage_changes=[],
                )
                for request_class in REQUEST_CLASSES
            },
        }
    )

    blocks = [
        Block(
            timestamp=fork.at_timestamp - 3,
            txs=deployments,
            header_verify=Header(requests_hash=Requests()),
            expected_block_access_list=deployment_bal,
        ),
        Block(
            timestamp=fork.at_timestamp - 2,
            txs=empty_calldata_transactions()
            + nonzero_value_transactions()
            + registration_transactions(0),
            header_verify=Header(requests_hash=Requests()),
        ),
        Block(
            timestamp=fork.at_timestamp - 1,
            txs=registration_transactions(1),
            header_verify=Header(requests_hash=Requests()),
        ),
        Block(
            timestamp=fork.at_timestamp,
            txs=empty_calldata_transactions()
            + nonzero_value_transactions()
            + registration_transactions(2),
            header_verify=Header(
                requests_hash=Requests(
                    *(
                        record
                        for request_class in REQUEST_CLASSES
                        for record in registrations[request_class][:3]
                    )
                )
            ),
            expected_block_access_list=fork_block_bal,
        ),
        Block(
            timestamp=fork.at_timestamp + 1,
            txs=empty_calldata_transactions()
            + nonzero_value_transactions()
            + registration_transactions(3),
            header_verify=Header(
                requests_hash=Requests(
                    *(
                        registrations[request_class][3]
                        for request_class in REQUEST_CLASSES
                    )
                )
            ),
        ),
        Block(
            timestamp=fork.at_timestamp + 2,
            header_verify=Header(requests_hash=Requests()),
        ),
    ]

    genesis_verifier = genesis_predeploys[Spec.LEANXMSS_VERIFIER]
    assert genesis_verifier is not None
    post: dict[Address, Account] = {
        Spec.LEANXMSS_VERIFIER: Account(nonce=1, code=genesis_verifier.code),
    }
    for request_class in REQUEST_CLASSES:
        predeploy = request_class.system_contract_address
        genesis_predeploy = genesis_predeploys[predeploy]
        assert genesis_predeploy is not None
        records = registrations[request_class]
        # The fork block emptied the queue, so the last registration took the
        # first item's slots again, and the inhibitor is zero.
        post[predeploy] = Account(
            nonce=1,
            code=genesis_predeploy.code,
            balance=0,
            storage=record_storage(records[1], 1)
            | record_storage(records[2], 2)
            | record_storage(records[3], 0),
        )

    blockchain_test(pre=pre, blocks=blocks, post=post)


@pytest.mark.valid_at_transition_to("EIP8483")
@pytest.mark.pre_alloc_mutable
@pytest.mark.parametrize(
    "request_class",
    [
        pytest.param(ValidatorPQRegistrationRequest, id="validator"),
        pytest.param(BuilderPQRegistrationRequest, id="builder"),
    ],
)
def test_pre_fork_value_guard_and_inhibitor_short_circuit(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
    fork: TransitionFork,
    request_class: PQRequestClass,
) -> None:
    """
    Before activation (no end-of-block EIP-8483 system calls), BAL isolates
    exact storage touches: a non-zero value call reverts before reading
    `INHIBITOR_STORAGE_SLOT` (`storage_reads=[]`), and a non-empty system call
    short-circuits touching only `INHIBITOR_STORAGE_SLOT` (`storage_reads=[]`,
    queue pointers preserved) until the fork block's empty system call clears
    it and dequeues the preserved records in FIFO order.
    """
    predeploy = request_class.system_contract_address
    deployer = pre.fund_eoa()
    del pre[Spec.LEANXMSS_VERIFIER]
    del pre[predeploy]
    verifier_deployment = FactoryDeployment.model_validate_json(
        leanxmss_verifier_factory_deployment_path().read_text()
    )
    queue_deployment = FactoryDeployment.model_validate_json(
        factory_deployment_path(request_class).read_text()
    )

    user = pre.fund_eoa()
    records = [
        request_class.from_index(i).with_source_address(user) for i in range(2)
    ]

    # Relay placed at SYSTEM_ADDRESS invokes the predeploy with non-empty
    # calldata in a pre-fork block, isolating the short-circuit storage writes.
    sys_made = relay(predeploy, RelayCall(b"\x01", 0, success=True))
    sys_addr = Address(Spec.SYSTEM_ADDRESS)
    pre[sys_addr] = Account(
        code=sys_made.code,
        storage=sys_made.storage.canary(),
    )
    blocked_relay, blocked_made = deploy_relay(
        pre, predeploy, RelayCall(records[0].calldata, 0, success=False)
    )
    driver = pre.fund_eoa()

    stored_records = record_storage(records[0], 0) | record_storage(
        records[1], 1
    )

    blockchain_test(
        pre=pre,
        blocks=[
            Block(
                timestamp=fork.at_timestamp - 4,
                txs=[
                    verifier_deployment.deploy_transaction(deployer),
                    queue_deployment.deploy_transaction(deployer),
                ],
                header_verify=Header(requests_hash=Requests()),
            ),
            # Non-zero value reverts before reading INHIBITOR_STORAGE_SLOT.
            Block(
                timestamp=fork.at_timestamp - 3,
                txs=[
                    Transaction(
                        sender=user,
                        to=predeploy,
                        value=1,
                        data=records[0].calldata,
                        expected_receipt=TransactionReceipt(status=0, logs=[]),
                    )
                ],
                header_verify=Header(requests_hash=Requests()),
                expected_block_access_list=BlockAccessListExpectation(
                    account_expectations={
                        predeploy: BalAccountExpectation(
                            balance_changes=[],
                            storage_reads=[],
                            storage_changes=[],
                        ),
                        Spec.LEANXMSS_VERIFIER: None,
                    }
                ),
            ),
            # Queue two pre-fork registrations.
            Block(
                timestamp=fork.at_timestamp - 2,
                txs=[
                    Transaction(
                        sender=user,
                        to=predeploy,
                        value=0,
                        data=record.calldata,
                    )
                    for record in records
                ],
                header_verify=Header(requests_hash=Requests()),
            ),
            # Non-empty system call short-circuits touching ONLY slot 0.
            Block(
                timestamp=fork.at_timestamp - 1,
                txs=[
                    Transaction(
                        sender=driver,
                        to=sys_addr,
                        data=sys_made.calldata,
                        expected_receipt=TransactionReceipt(logs=[]),
                    ),
                    Transaction(
                        sender=driver,
                        to=blocked_relay,
                        data=blocked_made.calldata,
                        expected_receipt=TransactionReceipt(logs=[]),
                    ),
                ],
                header_verify=Header(requests_hash=Requests()),
                expected_block_access_list=BlockAccessListExpectation(
                    account_expectations={
                        predeploy: BalAccountExpectation(
                            storage_reads=[],
                            storage_changes=[
                                BalStorageSlot.from_changes(
                                    request_class.inhibitor_slot,
                                    (1, Spec.INHIBITOR),
                                ),
                            ],
                        ),
                        Spec.LEANXMSS_VERIFIER: None,
                    }
                ),
                expected_post_state={
                    predeploy: Account(
                        balance=0,
                        storage={
                            request_class.inhibitor_slot: Spec.INHIBITOR,
                            request_class.queue_tail_slot: 2,
                            **stored_records,
                        },
                    )
                },
            ),
            # Fork block's empty system call clears INHIBITOR and dequeues
            # both preserved records in FIFO order.
            Block(
                timestamp=fork.at_timestamp,
                header_verify=Header(requests_hash=Requests(*records)),
                expected_block_access_list=BlockAccessListExpectation(
                    account_expectations={
                        predeploy: BalAccountExpectation(
                            storage_changes=[
                                BalStorageSlot.from_changes(
                                    request_class.inhibitor_slot, (1, 0)
                                ),
                                BalStorageSlot.from_changes(
                                    request_class.queue_tail_slot, (1, 0)
                                ),
                            ]
                        )
                    }
                ),
            ),
        ],
        post={
            sys_addr: Account(storage=sys_made.storage, balance=0),
            blocked_relay: Account(storage=blocked_made.storage, balance=0),
            predeploy: Account(balance=0, storage=stored_records),
        },
    )


@pytest.mark.valid_at_transition_to("EIP8483")
@pytest.mark.exception_test
@EIPChecklist.BlockLevelConstraint.Test.ForkTransition.AcceptedAfterFork()
@EIPChecklist.BlockLevelConstraint.Test.ForkTransition.RejectedAfterFork()
def test_bal_item_allowance_starts_at_fork(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
    fork: TransitionFork,
) -> None:
    """
    The `BAL_SYSTEM_ITEMS` allowance starts at the fork block: one item over
    the cap the gas limit pays for is invalid before the fork and valid at
    it, and the fork block is still invalid one item over the new cap.
    """
    before = fork.fork_at(timestamp=fork.at_timestamp - 1)
    after = fork.fork_at(timestamp=fork.at_timestamp)
    gas_limit = before.minimum_block_gas_limit()

    def withdrawals_over_cap(block_fork: Fork) -> list[Withdrawal]:
        """Return zero-amount withdrawals one item over the fork's cap."""
        count = (
            block_fork.block_access_list_item_limit(gas_limit)
            - block_fork.empty_block_bal_item_count()
            + 1
        )
        return [
            Withdrawal(
                index=i,
                validator_index=0,
                address=pre.nonexistent_account(),
                amount=0,
            )
            for i in range(count)
        ]

    over_paid_cap = withdrawals_over_cap(before)
    blockchain_test(
        pre=pre,
        post={},
        genesis_environment=Environment(gas_limit=gas_limit),
        blocks=[
            Block(
                timestamp=fork.at_timestamp - 1,
                withdrawals=over_paid_cap,
                exception=BlockException.BLOCK_ACCESS_LIST_GAS_LIMIT_EXCEEDED,
            ),
            Block(
                timestamp=fork.at_timestamp,
                withdrawals=withdrawals_over_cap(after),
                exception=BlockException.BLOCK_ACCESS_LIST_GAS_LIMIT_EXCEEDED,
            ),
            Block(timestamp=fork.at_timestamp, withdrawals=over_paid_cap),
        ],
    )
