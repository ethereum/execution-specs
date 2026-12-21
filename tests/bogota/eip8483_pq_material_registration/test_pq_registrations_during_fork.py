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
    FeeSystemContractRequest,
    Fork,
    Header,
    Op,
    Requests,
    Storage,
    SystemContractInteractionTransaction,
    Transaction,
    TransactionReceipt,
    TransitionFork,
    ValidatorPQRegistrationRequest,
    Withdrawal,
    compute_create2_address,
)

from .helpers import (
    PQRequestClass,
    factory_deployment_path,
    record_storage,
)
from .spec import ref_spec_8483

REFERENCE_SPEC_GIT_PATH = ref_spec_8483.git_path
REFERENCE_SPEC_VERSION = ref_spec_8483.version

REQUEST_CLASSES: list[PQRequestClass] = [
    ValidatorPQRegistrationRequest,
    BuilderPQRegistrationRequest,
]


@pytest.mark.valid_at_transition_to("Bogota")
@pytest.mark.pre_alloc_mutable
@EIPChecklist.SystemContract.Test.ForkTransition.CallBeforeFork()
@EIPChecklist.SystemContract.Test.ValueTransfer.Fee.Under()
@EIPChecklist.SystemContract.Test.InputLengths.Zero()
def test_registrations_during_fork(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
    fork: TransitionFork,
) -> None:
    """
    Deploy both predeploys through the EIP-7997 factory before the fork and
    verify the pre-fork fixed fee, fork-block dequeue and BAL reset, and
    post-fork dynamic fee transition.
    """
    genesis_predeploys = Alloc.model_validate(
        fork.transitions_to().pre_allocation_blockchain()
    )
    deployer = pre.fund_eoa()
    deployments: list[Transaction] = []
    senders: dict[type[FeeSystemContractRequest], EOA] = {}
    # One registration per block for each class: three at the fixed fee,
    # the last at the minimum dynamic fee.
    registrations: dict[
        type[FeeSystemContractRequest], Sequence[FeeSystemContractRequest]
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
        registrations[request_class] = [
            request_class.from_index(i)
            .copy(fee=request_class.pre_fork_fee)
            .with_source_address(senders[request_class])
            for i in range(3)
        ] + [
            request_class.from_index(3)
            .copy(fee=request_class.get_fee(0))
            .with_source_address(senders[request_class])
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

    # Single shared fee-getter contract: calldata is `slot (32 B) || predeploy
    # (32 B)` and writes `(success, return_size, fee)` to `slot..slot+2`.
    getter_storage = Storage()
    getter_calldata: dict[
        tuple[type[FeeSystemContractRequest], str], bytes
    ] = {}
    for request_class in REQUEST_CLASSES:
        # The fork block's transactions run before its system call, so the
        # fee is still the fixed one there.
        for when, fee in (
            ("pre_fork", request_class.pre_fork_fee),
            ("fork_block", request_class.pre_fork_fee),
            ("post_fork", request_class.get_fee(0)),
        ):
            slot = getter_storage.store_next(1)
            getter_storage.store_next(32)
            getter_storage.store_next(fee)
            getter_calldata[request_class, when] = slot.to_bytes(
                32, "big"
            ) + bytes(request_class.system_contract_address).rjust(32, b"\x00")
    fee_getter = pre.deploy_contract(
        Op.SSTORE(
            Op.CALLDATALOAD(0),
            Op.CALL(Op.GAS, Op.CALLDATALOAD(32), 0, 0, 0, 0, 32),
        )
        + Op.SSTORE(Op.ADD(Op.CALLDATALOAD(0), 1), Op.RETURNDATASIZE)
        + Op.SSTORE(Op.ADD(Op.CALLDATALOAD(0), 2), Op.MLOAD(0)),
        storage=getter_storage.canary(),
    )
    getter_sender = pre.fund_eoa()

    def getter_transactions(when: str) -> list[Transaction]:
        return [
            Transaction(
                sender=getter_sender,
                to=fee_getter,
                data=getter_calldata[request_class, when],
            )
            for request_class in REQUEST_CLASSES
        ]

    # Registrations paying one wei less than the fixed fee revert before fork.
    underpaid_sender = pre.fund_eoa()
    underpaid_transactions = [
        Transaction(
            sender=underpaid_sender,
            to=request_class.system_contract_address,
            value=request_class.pre_fork_fee - 1,
            data=request_class.from_index(4).calldata,
            expected_receipt=TransactionReceipt(status=0, logs=[]),
        )
        for request_class in REQUEST_CLASSES
    ]

    # Fork block has one fee-getter tx and one registration tx per class.
    fork_sys_idx = 2 * len(REQUEST_CLASSES) + 1
    fork_block_bal = BlockAccessListExpectation(
        account_expectations={
            request_class.system_contract_address: BalAccountExpectation(
                storage_reads=[request_class.queue_head_slot],
                storage_changes=[
                    BalStorageSlot.from_changes(
                        request_class.excess_slot, (fork_sys_idx, 0)
                    ),
                    BalStorageSlot.from_changes(
                        request_class.count_slot,
                        (len(REQUEST_CLASSES) + idx + 1, 3),
                        (fork_sys_idx, 0),
                    ),
                    BalStorageSlot.from_changes(
                        request_class.queue_tail_slot,
                        (len(REQUEST_CLASSES) + idx + 1, 3),
                        (fork_sys_idx, 0),
                    ),
                ],
            )
            for idx, request_class in enumerate(REQUEST_CLASSES)
        }
    )

    # Each constructor stores `excess_pre_fork` in the excess slot, which
    # selects the fixed fee until the first system call.
    deployment_bal = BlockAccessListExpectation(
        account_expectations={
            request_class.system_contract_address: BalAccountExpectation(
                storage_changes=[
                    BalStorageSlot.from_changes(
                        request_class.excess_slot,
                        (index + 1, request_class.excess_pre_fork),
                    )
                ],
            )
            for index, request_class in enumerate(REQUEST_CLASSES)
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
            txs=getter_transactions("pre_fork")
            + underpaid_transactions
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
            txs=getter_transactions("fork_block")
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
            txs=getter_transactions("post_fork")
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

    post: dict[Address, Account] = {
        fee_getter: Account(storage=getter_storage)
    }
    for request_class in REQUEST_CLASSES:
        predeploy = request_class.system_contract_address
        genesis_predeploy = genesis_predeploys[predeploy]
        assert genesis_predeploy is not None
        records = registrations[request_class]
        # The fork block emptied the queue, so the last registration took the
        # first item's slots again, and the excess and count are zero.
        post[predeploy] = Account(
            nonce=1,
            code=genesis_predeploy.code,
            balance=sum(record.value for record in records),
            storage=record_storage(records[1], 1)
            | record_storage(records[2], 2)
            | record_storage(records[3], 0),
        )

    blockchain_test(pre=pre, blocks=blocks, post=post)


@pytest.mark.valid_at_transition_to("Bogota")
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
