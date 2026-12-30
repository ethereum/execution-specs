"""
Deployment tests for
[EIP-8483: Post-Quantum Material Registration](https://eips.ethereum.org/EIPS/eip-8483).
"""

from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Generator

import pytest
from execution_testing import (
    Account,
    Address,
    Alloc,
    BalAccountExpectation,
    BalBalanceChange,
    BalCodeChange,
    BalNonceChange,
    Block,
    BlockAccessListExpectation,
    BlockchainTestFiller,
    BuilderPQRegistrationRequest,
    EIPChecklist,
    FactoryDeployment,
    Fork,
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
    keccak256,
)
from execution_testing.forks import Bogota

from .helpers import (
    PQ_REQUEST_CLASSES,
    factory_deployment_path,
    leanxmss_verifier_factory_deployment_path,
    record_storage,
)
from .spec import Spec, ref_spec_8483

REFERENCE_SPEC_GIT_PATH = ref_spec_8483.git_path
REFERENCE_SPEC_VERSION = ref_spec_8483.version

DEPLOYMENT_PATHS: dict[Address, Path] = {
    ValidatorPQRegistrationRequest.system_contract_address: (
        factory_deployment_path(ValidatorPQRegistrationRequest)
    ),
    BuilderPQRegistrationRequest.system_contract_address: (
        factory_deployment_path(BuilderPQRegistrationRequest)
    ),
    Spec.LEANXMSS_VERIFIER: leanxmss_verifier_factory_deployment_path(),
}
"""The factory deployment of each contract of the EIP, by its address."""

with_each_contract = pytest.mark.parametrize(
    "contract",
    [
        pytest.param(address, id=path.stem.removesuffix("_factory_deploy"))
        for address, path in DEPLOYMENT_PATHS.items()
    ],
)
"""Parametrize a test with the address of each contract of the EIP."""


def registrations(
    pre: Alloc, *request_classes: type[QueuedSystemContractRequest]
) -> tuple[list[Transaction], list[QueuedSystemContractRequest]]:
    """
    Return one zero-value registration per class, and the requests they
    queue.
    """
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
    return txs, requests


def first_record_storage(
    records: Sequence[QueuedSystemContractRequest], contract: Address
) -> dict[int, int]:
    """
    Return the slots that the record of `contract`, if it has one, takes
    as the first item of its queue.
    """
    for record in records:
        if record.system_contract_address == contract:
            return record_storage(record, 0)
    return {}


def registration_block(
    pre: Alloc, *request_classes: type[QueuedSystemContractRequest]
) -> Block:
    """Return a block with one zero-value registration per class."""
    txs, requests = registrations(pre, *request_classes)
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
    non_payable_constructor=True,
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


@dataclass(frozen=True)
class FactoryCall:
    """
    A call to the factory with a contract's salt and init code.

    A `reverted` call is made from a frame that reverts when the factory
    returns.
    """

    deploys: bool
    value: int = 0
    gas: int | None = None
    reverted: bool = False


def genesis_account(fork: Fork, address: Address) -> Account:
    """Return the account that `fork` allocates at `address`."""
    account = Alloc.model_validate(fork.pre_allocation_blockchain())[address]
    assert account is not None
    return account


def factory_deployment(contract: Address) -> FactoryDeployment:
    """Return the factory deployment that puts a contract at `contract`."""
    deployment = FactoryDeployment.model_validate_json(
        DEPLOYMENT_PATHS[contract].read_text()
    )
    assert contract == compute_create2_address(
        deployment.factory, deployment.salt, deployment.initcode
    ), "the fork's address is not the one of this init code"
    return deployment


def deploy_factory_caller(
    pre: Alloc,
    deployment: FactoryDeployment,
    calls: Sequence[FactoryCall],
    *,
    contract: Address,
    code: bytes,
    deployed: bool,
) -> tuple[Address, Account]:
    """
    Deploy a contract that makes `calls` to the factory with the
    transaction's calldata, and return it with the account it ends as.

    It stores whether each call succeeded and the code hash it then finds
    at `contract`: that of `code` once the contract is deployed, which
    `deployed` says it is before the calls, and zero until then.
    """
    storage = Storage()
    caller_code = Op.CALLDATACOPY(0, 0, Op.CALLDATASIZE)
    for call in calls:
        assert not (call.reverted and call.deploys)
        deployed = deployed or call.deploys
        factory_call = Op.CALL(
            gas=Op.GAS if call.gas is None else call.gas,
            address=deployment.factory,
            value=call.value,
            args_size=Op.CALLDATASIZE,
        )
        if call.reverted:
            # The frame reverts with whether its factory call succeeded,
            # which the caller stores after the result of the frame.
            reverting_frame = pre.deploy_contract(
                Op.CALLDATACOPY(0, 0, Op.CALLDATASIZE)
                + Op.MSTORE(0, factory_call)
                + Op.REVERT(0, 32)
            )
            caller_code += Op.SSTORE(
                storage.store_next(False),
                Op.CALL(
                    address=reverting_frame,
                    args_size=Op.CALLDATASIZE,
                    ret_offset=Op.CALLDATASIZE,
                    ret_size=32,
                ),
            ) + Op.SSTORE(storage.store_next(True), Op.MLOAD(Op.CALLDATASIZE))
        else:
            caller_code += Op.SSTORE(
                storage.store_next(call.deploys), factory_call
            )
        caller_code += Op.SSTORE(
            storage.store_next(keccak256(code) if deployed else 0),
            Op.EXTCODEHASH(contract),
        )
    spent = sum(call.value for call in calls if call.deploys)
    caller = pre.deploy_contract(
        caller_code,
        balance=sum(call.value for call in calls),
        storage=storage.canary(),
    )
    return caller, Account(storage=storage, balance_change=-spent)


def least_factory_call_gas(
    fork: Fork,
    deployment: FactoryDeployment,
    *,
    code_deposit: bool,
    non_payable: bool,
) -> int:
    """
    Return the least gas with which a zero-value factory call runs the init
    code to its end, and with `code_deposit` also pays for the code deposit,
    in a transaction with no state gas reservoir.
    """
    init_code_size = len(deployment.initcode)
    until_init_code = (
        Op.ADD(Op.CALLDATASIZE, 2**256 - 32)
        + Op.PUSH1[0]
        + Op.CALLDATACOPY(
            dest_offset=Op.DUP3,
            offset=0x20,
            size=Op.DUP2,
            data_size=init_code_size,
            new_memory_size=init_code_size,
        )
        + Op.CREATE2(
            value=Op.CALLVALUE,
            offset=Op.DUP3,
            size=Op.DUP3,
            salt=Op.CALLDATALOAD(Op.DUP1),
            init_code_size=init_code_size,
        )
    )
    factory_code = genesis_account(fork, deployment.factory).code
    assert factory_code.startswith(bytes(until_init_code))

    constructor_size = 0x12 if non_payable else 0x0A
    code_size = init_code_size - constructor_size
    copy_code = (
        Op.PUSH2[code_size]
        + Op.DUP1
        + Op.PUSH1[constructor_size]
        + Op.PUSH0
        + Op.CODECOPY(data_size=code_size, new_memory_size=code_size)
        + Op.PUSH0
    )
    deposit = Op.RETURN(code_deposit_size=code_size)
    if non_payable:
        until_code_deposit = Op.JUMPI(0x0E, Op.CALLVALUE) + copy_code
        rejected_value = Op.JUMPDEST + Op.REVERT(Op.PUSH0, Op.PUSH0)
        constructor = bytes(until_code_deposit + deposit + rejected_value)
    else:
        until_code_deposit = copy_code
        constructor = bytes(until_code_deposit + deposit)
    assert len(constructor) == constructor_size
    assert deployment.initcode.startswith(constructor)

    init_code_gas = until_code_deposit.gas_cost(fork)
    if code_deposit:
        init_code_gas += deposit.gas_cost(fork)
    # CREATE2 keeps a 64th of the factory's gas, so leave the factory the
    # least gas of which the other 63 parts are what the init code needs.
    factory_gas = init_code_gas + (init_code_gas - 1) // 63
    assert fork.max_call_gas_forwarded(factory_gas) == init_code_gas
    assert fork.max_call_gas_forwarded(factory_gas - 1) < init_code_gas
    return until_init_code.gas_cost(fork) + factory_gas


@pytest.mark.valid_at_transition_to("EIP8483")
@pytest.mark.pre_alloc_mutable
@with_each_contract
@pytest.mark.parametrize(
    "attempt",
    [
        "value",
        "out_of_gas_in_init_code",
        "out_of_gas_in_code_deposit",
        "reverted",
        "least_gas",
    ],
)
@pytest.mark.parametrize(
    "separate_blocks", [False, True], ids=["one_transaction", "two_blocks"]
)
def test_deployment_attempts(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
    fork: TransitionFork,
    contract: Address,
    attempt: str,
    separate_blocks: bool,
) -> None:
    """
    Verify which factory call deploys each contract and that a follow-up call
    fails.

    A factory call that has too little gas or is reverted by its caller leaves
    nothing at the contract's address, as does a call with value for the
    non-payable verifier, so the next call deploys it. The registration
    constructors do not check `callvalue`, so a factory call with value deploys
    them and leaves that value in their balance. Both queues then take a
    registration.
    """
    code = genesis_account(fork.transitions_to(), contract).code
    del pre[contract]
    deployment = factory_deployment(contract)
    before_fork = fork.transitions_from()
    non_payable = contract == Spec.LEANXMSS_VERIFIER

    if attempt == "value":
        first = FactoryCall(deploys=not non_payable, value=1)
    elif attempt == "out_of_gas_in_init_code":
        least_gas = least_factory_call_gas(
            before_fork,
            deployment,
            code_deposit=False,
            non_payable=non_payable,
        )
        first = FactoryCall(deploys=False, gas=least_gas - 1)
    elif attempt == "out_of_gas_in_code_deposit":
        least_gas = least_factory_call_gas(
            before_fork,
            deployment,
            code_deposit=True,
            non_payable=non_payable,
        )
        first = FactoryCall(deploys=False, gas=least_gas - 1)
    elif attempt == "reverted":
        first = FactoryCall(deploys=False, reverted=True)
    elif attempt == "least_gas":
        least_gas = least_factory_call_gas(
            before_fork,
            deployment,
            code_deposit=True,
            non_payable=non_payable,
        )
        first = FactoryCall(deploys=True, gas=least_gas)
    else:
        raise ValueError(f"unknown attempt {attempt}")
    calls = [first, FactoryCall(deploys=not first.deploys)]

    transactions = [[call] for call in calls] if separate_blocks else [calls]
    blocks: list[Block] = []
    post: dict[Address, Account] = {}
    deployed = False
    for index, transaction_calls in enumerate(transactions):
        caller, post[caller] = deploy_factory_caller(
            pre,
            deployment,
            transaction_calls,
            contract=contract,
            code=code,
            deployed=deployed,
        )
        deployed_value = sum(
            call.value for call in transaction_calls if call.deploys
        )
        if any(call.deploys for call in transaction_calls):
            deployed = True
            contract_changes = BalAccountExpectation(
                nonce_changes=[BalNonceChange(post_nonce=1)],
                balance_changes=(
                    [BalBalanceChange(post_balance=deployed_value)]
                    if deployed_value
                    else []
                ),
                code_changes=[BalCodeChange(new_code=code)],
                storage_changes=[],
            )
        else:
            contract_changes = BalAccountExpectation.empty()
        blocks.append(
            Block(
                timestamp=fork.at_timestamp - len(transactions) + index,
                txs=[
                    Transaction(
                        sender=pre.fund_eoa(),
                        to=caller,
                        data=deployment.salt + deployment.initcode,
                        # The gas of each call pays for all its state gas.
                        state_gas_reservoir=0,
                    )
                ],
                expected_block_access_list=BlockAccessListExpectation(
                    account_expectations={contract: contract_changes}
                ),
            )
        )

    txs, records = registrations(pre, *PQ_REQUEST_CLASSES)
    blocks.append(
        Block(
            timestamp=fork.at_timestamp,
            txs=txs,
            header_verify=Header(requests_hash=Requests(*records)),
        )
    )
    post[contract] = Account(
        code=code,
        nonce=1,
        balance=sum(call.value for call in calls if call.deploys),
        storage=first_record_storage(records, contract),
    )
    post[deployment.factory] = Account(nonce_change=1, balance_change=0)

    blockchain_test(pre=pre, blocks=blocks, post=post)


@pytest.mark.valid_from("EIP8483")
@pytest.mark.execute(pytest.mark.skip(reason="The proofs are for chain ID 1"))
@with_each_contract
def test_deployment_over_deployed_contract(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
    fork: Fork,
    contract: Address,
) -> None:
    """
    A factory call for a contract that is already at its address fails, and
    leaves the contract's code and the record in its queue as they were.
    """
    code = genesis_account(fork, contract).code
    deployment = factory_deployment(contract)
    caller, caller_post = deploy_factory_caller(
        pre,
        deployment,
        [FactoryCall(deploys=False)],
        contract=contract,
        code=code,
        deployed=True,
    )
    # The records are in the queues when the factory is called, and the
    # system calls at the end of the block return them.
    txs, records = registrations(pre, *PQ_REQUEST_CLASSES)
    txs.append(
        Transaction(
            sender=pre.fund_eoa(),
            to=caller,
            data=deployment.salt + deployment.initcode,
        )
    )

    blockchain_test(
        pre=pre,
        blocks=[
            Block(
                txs=txs,
                header_verify=Header(requests_hash=Requests(*records)),
                expected_block_access_list=BlockAccessListExpectation(
                    account_expectations={
                        contract: BalAccountExpectation(
                            nonce_changes=[],
                            balance_changes=[],
                            code_changes=[],
                        )
                    }
                ),
            )
        ],
        post={
            caller: caller_post,
            contract: Account(
                code=code,
                nonce_change=0,
                balance_change=0,
                storage=first_record_storage(records, contract),
            ),
            deployment.factory: Account(nonce_change=0, balance_change=0),
        },
    )
