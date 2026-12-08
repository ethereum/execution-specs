"""
Fork-transition tests for
[EIP-8483: Post-Quantum Material Registration](https://eips.ethereum.org/EIPS/eip-8483).
"""

from typing import Dict, List, Sequence

import pytest
from execution_testing import (
    EOA,
    Account,
    Address,
    Alloc,
    Block,
    BlockchainTestFiller,
    BlockException,
    EIPChecklist,
    FeeSystemContractRequest,
    Header,
    PQBuilderRegistrationRequest,
    PQValidatorRegistrationRequest,
    Requests,
    SystemContractInteractionTransaction,
    Transaction,
    TransitionFork,
)

from .helpers import (
    PQRequestClass,
    call_results_relay,
    deploy_fee_getter,
    factory_deployment,
    record_storage,
    with_both_registrations,
    without_code_access_list,
)
from .spec import ref_spec_8483

REFERENCE_SPEC_GIT_PATH = ref_spec_8483.git_path
REFERENCE_SPEC_VERSION = ref_spec_8483.version

REQUEST_CLASSES: List[PQRequestClass] = [
    PQValidatorRegistrationRequest,
    PQBuilderRegistrationRequest,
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
    The predeploys are deployed through the EIP-7997 factory before the
    fork, and they leave the code that the fork allocates at genesis.
    Registrations sent before the fork pay the constructor's fixed fee and
    stay queued, since no system call runs before it, and one that pays less
    reverts. The fork block's system call returns them in order with the
    fork block's own, and from the next block on a registration pays the
    dynamic fee.
    """
    genesis_predeploys = Alloc.model_validate(
        fork.transitions_to().pre_allocation_blockchain()
    )
    deployer = pre.fund_eoa()
    deployments: List[Transaction] = []
    senders: Dict[type[FeeSystemContractRequest], EOA] = {}
    # One registration per block for each class: three at the fixed fee,
    # the last at the minimum dynamic fee.
    registrations: Dict[
        type[FeeSystemContractRequest], Sequence[FeeSystemContractRequest]
    ] = {}
    for request_class in REQUEST_CLASSES:
        del pre[request_class.system_contract_address]
        deployments.append(
            factory_deployment(request_class).deploy_transaction(deployer)
        )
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

    def registration_transactions(index: int) -> List[Transaction]:
        return [
            tx
            for request_class in REQUEST_CLASSES
            for tx in SystemContractInteractionTransaction(
                sender_account=senders[request_class],
                requests=[registrations[request_class][index]],
            ).transactions()
        ]

    getters = {}
    getter_storage = {}
    for request_class in REQUEST_CLASSES:
        # The fork block's transactions run before its system call, so the
        # fee is still the fixed one there.
        for when, fee in (
            ("pre_fork", request_class.pre_fork_fee),
            ("fork_block", request_class.pre_fork_fee),
            ("post_fork", request_class.get_fee(0)),
        ):
            getter, storage = deploy_fee_getter(
                pre, request_class.system_contract_address, fee
            )
            getters[request_class, when] = getter
            getter_storage[getter] = storage
    getter_sender = pre.fund_eoa()

    def getter_transactions(when: str) -> List[Transaction]:
        return [
            Transaction(sender=getter_sender, to=getters[request_class, when])
            for request_class in REQUEST_CLASSES
        ]

    # A registration that pays one wei less than the fixed fee, before the
    # fork.
    underpaid_sender = pre.fund_eoa()
    underpaid_transactions: List[Transaction] = []
    underpaid_relays: Dict[Address, Account] = {}
    for request_class in REQUEST_CLASSES:
        underpaid = request_class.from_index(4).copy(
            fee=request_class.pre_fork_fee - 1
        )
        relay, data, relay_storage = call_results_relay(
            pre,
            [
                (
                    request_class.system_contract_address,
                    underpaid.calldata,
                    underpaid.value,
                    False,
                )
            ],
        )
        underpaid_transactions.append(
            Transaction(sender=underpaid_sender, to=relay, data=data)
        )
        underpaid_relays[relay] = Account(
            storage=relay_storage, balance=underpaid.value
        )

    blocks = [
        Block(
            timestamp=fork.at_timestamp - 3,
            txs=deployments,
            header_verify=Header(requests_hash=Requests()),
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

    post: Dict[Address, Account] = {
        getter: Account(storage=storage)
        for getter, storage in getter_storage.items()
    }
    post |= underpaid_relays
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
@pytest.mark.pre_alloc_mutable
@pytest.mark.exception_test
@pytest.mark.parametrize(
    "has_balance",
    [
        pytest.param(False, id="no_account"),
        pytest.param(True, id="balance_without_code"),
    ],
)
@with_both_registrations
def test_predeploy_without_code_at_fork(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
    fork: TransitionFork,
    request_class: type[FeeSystemContractRequest],
    has_balance: bool,
) -> None:
    """
    A block before the fork is valid without code at a registration
    predeploy, and the first block of the fork is invalid.
    """
    predeploy = request_class.system_contract_address
    if has_balance:
        pre[predeploy] = Account(balance=1)
    else:
        del pre[predeploy]

    blockchain_test(
        pre=pre,
        blocks=[
            Block(
                timestamp=fork.at_timestamp - 1,
                header_verify=Header(requests_hash=Requests()),
            ),
            Block(
                timestamp=fork.at_timestamp,
                exception=BlockException.SYSTEM_CONTRACT_EMPTY,
                expected_block_access_list=without_code_access_list(predeploy),
            ),
        ],
        post={},
        # Every block of the fork calls the predeploy, so no block can
        # follow this one.
        sync_block=False,
    )
