"""
Deployment tests for
[EIP-8483: Post-Quantum Material Registration](https://eips.ethereum.org/EIPS/eip-8483).
"""

import pytest
from execution_testing import (
    Account,
    Alloc,
    Block,
    BlockchainTestFiller,
    FeeSystemContractRequest,
    Header,
    Requests,
    Transaction,
    TransitionFork,
    compute_create2_address,
)

from .helpers import (
    call_results_relay,
    deploy_fee_getter,
    factory_deployment,
    record_storage,
    with_both_registrations,
)
from .spec import Spec, ref_spec_8483

REFERENCE_SPEC_GIT_PATH = ref_spec_8483.git_path
REFERENCE_SPEC_VERSION = ref_spec_8483.version


@pytest.mark.valid_at_transition_to("Bogota")
@with_both_registrations
def test_constructor(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
    fork: TransitionFork,
    request_class: type[FeeSystemContractRequest],
) -> None:
    """
    The init code of a predeploy, deployed through the EIP-7997 factory
    before the fork, leaves the code that Bogota pre-allocates and
    `EXCESS_PRE_FORK` in the excess slot. The fee getter then returns the
    fixed fee, and a registration is queued if it pays that fee and reverts
    if it pays less.

    Until the EIP chooses a salt, the deployment uses a zero salt, so the
    contract isn't at the fork's address and no system call reaches it.
    """
    deployment = factory_deployment(request_class)
    contract = compute_create2_address(
        deployment.factory, deployment.salt, deployment.initcode
    )
    assert contract != request_class.system_contract_address
    genesis_predeploy = Alloc.model_validate(
        fork.transitions_to().pre_allocation_blockchain()
    )[request_class.system_contract_address]
    assert genesis_predeploy is not None

    getter, getter_storage = deploy_fee_getter(
        pre, contract, Spec.PRE_FORK_FEE
    )
    # From index 1, since the last slot of the first validator request is
    # zero.
    paid = request_class.from_index(1).copy(fee=Spec.PRE_FORK_FEE)
    underpaid = request_class.from_index(2).copy(fee=Spec.PRE_FORK_FEE - 1)
    relay, relay_data, relay_storage = call_results_relay(
        pre,
        [
            (contract, paid.calldata, paid.value, True),
            (contract, underpaid.calldata, underpaid.value, False),
        ],
    )
    record = paid.with_source_address(relay)
    sender = pre.fund_eoa()

    blockchain_test(
        pre=pre,
        blocks=[
            Block(
                timestamp=fork.at_timestamp - 2,
                txs=[deployment.deploy_transaction(sender)],
            ),
            Block(
                timestamp=fork.at_timestamp - 1,
                txs=[
                    Transaction(sender=sender, to=getter),
                    Transaction(sender=sender, to=relay, data=relay_data),
                ],
                header_verify=Header(requests_hash=Requests()),
            ),
        ],
        post={
            getter: Account(storage=getter_storage),
            relay: Account(storage=relay_storage),
            contract: Account(
                nonce=1,
                code=genesis_predeploy.code,
                balance=paid.value,
                storage={
                    request_class.excess_slot: Spec.EXCESS_PRE_FORK,
                    request_class.count_slot: 1,
                    request_class.queue_tail_slot: 1,
                }
                | record_storage(record, 0),
            ),
        },
    )
