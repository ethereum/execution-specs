"""
Deployment tests for
[EIP-8483: Post-Quantum Material Registration](https://eips.ethereum.org/EIPS/eip-8483).
"""

from typing import Any, Generator

import pytest
from execution_testing import (
    Alloc,
    Block,
    BuilderPQRegistrationRequest,
    EIPChecklist,
    FeeSystemContractRequest,
    Header,
    Requests,
    Transaction,
    TransitionFork,
    ValidatorPQRegistrationRequest,
    generate_system_contract_deploy_test,
)
from execution_testing.forks import Bogota

from .helpers import factory_deployment_path
from .spec import ref_spec_8483

REFERENCE_SPEC_GIT_PATH = ref_spec_8483.git_path
REFERENCE_SPEC_VERSION = ref_spec_8483.version


def registration_block(
    pre: Alloc, request_class: type[FeeSystemContractRequest]
) -> Block:
    """
    Return a block with a registration that pays the minimum fee, which is
    the fee once the first system call has run.
    """
    sender = pre.fund_eoa()
    request = (
        request_class.from_index(0)
        .copy(fee=request_class.get_fee(0))
        .with_source_address(sender)
    )
    return Block(
        txs=[
            Transaction(
                sender=sender,
                to=request_class.system_contract_address,
                value=request.value,
                data=request.calldata,
            )
        ],
        header_verify=Header(requests_hash=Requests(request)),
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
