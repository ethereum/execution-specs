"""
Deployment tests for
[EIP-8483: Post-Quantum Material Registration](https://eips.ethereum.org/EIPS/eip-8483).
"""

from pathlib import Path
from typing import Any, Generator

import pytest
from execution_testing import (
    Account,
    Address,
    Alloc,
    Block,
    BlockchainTestFiller,
    BuilderPQRegistrationRequest,
    EIPChecklist,
    FactoryDeployment,
    FeeSystemContractRequest,
    Fork,
    Header,
    Requests,
    Transaction,
    TransactionReceipt,
    TransitionFork,
    ValidatorPQRegistrationRequest,
    generate_system_contract_deploy_test,
)
from execution_testing.forks import Bogota

from .helpers import (
    PQ_REQUEST_CLASSES,
    factory_deployment_path,
    leanxmss_verifier_factory_deployment_path,
)
from .spec import Spec, ref_spec_8483

REFERENCE_SPEC_GIT_PATH = ref_spec_8483.git_path
REFERENCE_SPEC_VERSION = ref_spec_8483.version


def registration_block(
    pre: Alloc, *request_classes: type[FeeSystemContractRequest]
) -> Block:
    """Return a block with one registration per class paying the fixed fee."""
    txs: list[Transaction] = []
    requests: list[FeeSystemContractRequest] = []
    for request_class in request_classes:
        sender = pre.fund_eoa()
        request = (
            request_class.from_index(0)
            .copy(fee=request_class.get_fee(0))
            .with_source_address(sender)
        )
        txs.append(
            Transaction(
                sender=sender,
                to=request_class.system_contract_address,
                value=request.value,
                data=request.calldata,
            )
        )
        requests.append(request)
    return Block(
        txs=txs,
        header_verify=Header(requests_hash=Requests(*requests)),
    )


@pytest.mark.eels_base_coverage
@EIPChecklist.SystemContract.Test.Deployment.Address()
@EIPChecklist.SystemContract.Test.Deployment.Missing()
@generate_system_contract_deploy_test(
    fork=Bogota,
    factory_json_path=factory_deployment_path(ValidatorPQRegistrationRequest),
    expected_deploy_address=ValidatorPQRegistrationRequest.system_contract_address,
    fail_on_empty_code=True,
)
def test_pq_validator_registration_contract_deployment(
    *,
    fork: TransitionFork,
    pre: Alloc,
    **kwargs: Any,
) -> Generator[Block, None, None]:
    """Verify a validator's registration after the contract is deployed."""
    yield registration_block(pre, ValidatorPQRegistrationRequest)


@pytest.mark.eels_base_coverage
@EIPChecklist.SystemContract.Test.Deployment.Address()
@EIPChecklist.SystemContract.Test.Deployment.Missing()
@generate_system_contract_deploy_test(
    fork=Bogota,
    factory_json_path=factory_deployment_path(BuilderPQRegistrationRequest),
    expected_deploy_address=(
        BuilderPQRegistrationRequest.system_contract_address
    ),
    fail_on_empty_code=True,
)
def test_pq_builder_registration_contract_deployment(
    *,
    fork: TransitionFork,
    pre: Alloc,
    **kwargs: Any,
) -> Generator[Block, None, None]:
    """Verify a builder's registration after the contract is deployed."""
    yield registration_block(pre, BuilderPQRegistrationRequest)


@EIPChecklist.SystemContract.Test.Deployment.Address()
@EIPChecklist.SystemContract.Test.Deployment.Missing()
@generate_system_contract_deploy_test(
    fork=Bogota,
    factory_json_path=leanxmss_verifier_factory_deployment_path(),
    expected_deploy_address=Spec.LEANXMSS_VERIFIER,
    fail_on_empty_code=False,
)
def test_leanxmss_verifier_deployment(
    *,
    fork: TransitionFork,
    pre: Alloc,
    **kwargs: Any,
) -> Generator[Block, None, None]:
    """
    Verify both registration queues succeed once the standalone leanXMSS
    verifier is deployed. A missing verifier does not invalidate an empty
    block because no system call invokes it.
    """
    yield registration_block(pre, *PQ_REQUEST_CLASSES)


@pytest.mark.valid_from("Bogota")
@pytest.mark.pre_alloc_mutable
@pytest.mark.parametrize(
    "deployment_path,address",
    [
        pytest.param(
            leanxmss_verifier_factory_deployment_path(),
            Spec.LEANXMSS_VERIFIER,
            id="verifier",
        ),
        *(
            pytest.param(
                factory_deployment_path(request_class),
                request_class.system_contract_address,
                id=name,
            )
            for request_class, name in (
                (ValidatorPQRegistrationRequest, "validator"),
                (BuilderPQRegistrationRequest, "builder"),
            )
        ),
    ],
)
def test_constructor_rejects_value(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
    fork: Fork,
    deployment_path: Path,
    address: Address,
) -> None:
    """
    The constructors are not payable: a deployment that sends a value
    reverts, and the same deployment without one then succeeds.
    """
    predeployed = Alloc.model_validate(fork.pre_allocation_blockchain())[
        address
    ]
    assert predeployed is not None
    del pre[address]
    deployment = FactoryDeployment.model_validate_json(
        deployment_path.read_text()
    )
    rejected, accepted = (
        Transaction(
            sender=pre.fund_eoa(),
            to=deployment.factory,
            value=value,
            data=deployment.salt + deployment.initcode,
            expected_receipt=TransactionReceipt(status=status, logs=[]),
        )
        for value, status in ((1, 0), (0, 1))
    )

    blockchain_test(
        pre=pre,
        blocks=[
            Block(
                txs=[rejected, accepted],
                header_verify=Header(requests_hash=Requests()),
            )
        ],
        post={
            address: Account(nonce=1, balance=0, code=predeployed.code),
        },
    )
