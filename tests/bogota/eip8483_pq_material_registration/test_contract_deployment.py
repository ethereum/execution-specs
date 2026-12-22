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
    Header,
    Op,
    QueuedSystemContractRequest,
    Requests,
    Storage,
    Transaction,
    TransitionFork,
    ValidatorPQRegistrationRequest,
    compute_create2_address,
    generate_system_contract_deploy_test,
)
from execution_testing.forks import Bogota

from .helpers import (
    PQ_REQUEST_CLASSES,
    REJECTED_ETH_VALUES,
    factory_deployment_path,
    leanxmss_verifier_factory_deployment_path,
)
from .spec import Spec, ref_spec_8483

REFERENCE_SPEC_GIT_PATH = ref_spec_8483.git_path
REFERENCE_SPEC_VERSION = ref_spec_8483.version


def registration_block(
    pre: Alloc, *request_classes: type[QueuedSystemContractRequest]
) -> Block:
    """Return a block with one zero-value registration per class."""
    txs: list[Transaction] = []
    requests: list[QueuedSystemContractRequest] = []
    for request_class in request_classes:
        sender = pre.fund_eoa()
        request = request_class.from_index(0).with_source_address(sender)
        txs.append(
            Transaction(
                sender=sender,
                to=request_class.system_contract_address,
                value=0,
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
    "deployment_path,expected_address",
    [
        pytest.param(
            factory_deployment_path(ValidatorPQRegistrationRequest),
            ValidatorPQRegistrationRequest.system_contract_address,
            id="validator",
        ),
        pytest.param(
            factory_deployment_path(BuilderPQRegistrationRequest),
            BuilderPQRegistrationRequest.system_contract_address,
            id="builder",
        ),
        pytest.param(
            leanxmss_verifier_factory_deployment_path(),
            Spec.LEANXMSS_VERIFIER,
            id="verifier",
        ),
    ],
)
def test_non_payable_constructors(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
    deployment_path: Path,
    expected_address: Address,
) -> None:
    """
    All three EIP-8483 constructors are non-payable: deploying through the
    EIP-7997 factory with any non-zero value reverts with empty data, leaves
    no code or balance behind, and a subsequent zero-value deployment lands
    at the expected address with the canonical runtime bytecode.
    """
    genesis_account = pre[expected_address]
    assert genesis_account is not None
    expected_code = genesis_account.code
    del pre[expected_address]

    deployment = FactoryDeployment.model_validate_json(
        deployment_path.read_text()
    )
    assert expected_address == compute_create2_address(
        deployment.factory, deployment.salt, deployment.initcode
    )
    payload = bytes(deployment.salt) + bytes(deployment.initcode)

    storage = Storage()
    code = Op.CALLDATACOPY(0, 0, Op.CALLDATASIZE)
    for value in REJECTED_ETH_VALUES:
        code += Op.SSTORE(
            storage.store_next(0),
            Op.CALL(
                Op.GAS,
                deployment.factory,
                value,
                0,
                Op.CALLDATASIZE,
                0,
                0,
            ),
        ) + Op.SSTORE(storage.store_next(0), Op.RETURNDATASIZE)
    ret_offset = len(payload)
    # Zero-value deployment succeeds and returns the 20-byte deployed address.
    code += (
        Op.SSTORE(storage.store_next(0), Op.EXTCODESIZE(expected_address))
        + Op.MSTORE(ret_offset, 0)
        + Op.SSTORE(
            storage.store_next(1),
            Op.CALL(
                Op.GAS,
                deployment.factory,
                0,
                0,
                Op.CALLDATASIZE,
                ret_offset,
                20,
            ),
        )
        + Op.SSTORE(storage.store_next(20), Op.RETURNDATASIZE)
        + Op.SSTORE(
            storage.store_next(int.from_bytes(bytes(expected_address), "big")),
            Op.SHR(96, Op.MLOAD(ret_offset)),
        )
    )
    total_rejected = sum(REJECTED_ETH_VALUES)
    deployer_relay = pre.deploy_contract(
        code, balance=total_rejected, storage=storage.canary()
    )

    blockchain_test(
        pre=pre,
        blocks=[
            Block(
                txs=[
                    Transaction(
                        sender=pre.fund_eoa(),
                        to=deployer_relay,
                        data=payload,
                    )
                ],
                header_verify=Header(requests_hash=Requests()),
            )
        ],
        post={
            deployer_relay: Account(storage=storage, balance=total_rejected),
            deployment.factory: Account(balance=0),
            expected_address: Account(
                nonce=1, balance=0, code=expected_code, storage={}
            ),
        },
    )
