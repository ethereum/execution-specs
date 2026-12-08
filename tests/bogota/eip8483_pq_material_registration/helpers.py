"""Helpers shared by the EIP-8483 tests."""

from pathlib import Path
from typing import Dict, List, Sequence, Tuple, Type

import pytest
from execution_testing import (
    Address,
    Alloc,
    BlockAccessListExpectation,
    Bytecode,
    FactoryDeployment,
    FeeSystemContractRequest,
    Op,
    PQBuilderRegistrationRequest,
    PQValidatorRegistrationRequest,
    Storage,
    compute_create2_address,
)

PQRequestClass = (
    Type[PQValidatorRegistrationRequest] | Type[PQBuilderRegistrationRequest]
)
"""Either request class, both of which build requests from a proof."""

with_both_registrations = pytest.mark.parametrize(
    "request_class",
    [
        pytest.param(PQValidatorRegistrationRequest, id="validator"),
        pytest.param(PQBuilderRegistrationRequest, id="builder"),
    ],
)
"""Parametrize a test with the validator and the builder request classes."""

SYS_ASM_CONTRACTS: Dict[Type[FeeSystemContractRequest], str] = {
    PQValidatorRegistrationRequest: "pq_validator_registrations",
    PQBuilderRegistrationRequest: "pq_builder_registrations",
}
"""The name of each predeploy's contract in sys-asm."""


def factory_deployment_path(
    request_class: Type[FeeSystemContractRequest],
) -> Path:
    """
    Return the file with the EIP-7997 factory deployment of
    `request_class`'s predeploy, which has the init code of sys-asm.
    """
    name = SYS_ASM_CONTRACTS[request_class]
    return Path(__file__).parent / f"{name}_factory_deploy.json"


def factory_deployment(
    request_class: Type[FeeSystemContractRequest],
) -> FactoryDeployment:
    """
    Load the EIP-7997 factory deployment of `request_class`'s predeploy.

    The fork's address of a predeploy is provisional: it is the one that
    this deployment gives, so it changes with the init code.
    """
    deployment = FactoryDeployment.model_validate_json(
        factory_deployment_path(request_class).read_text()
    )
    assert request_class.system_contract_address == compute_create2_address(
        deployment.factory, deployment.salt, deployment.initcode
    ), "the fork's address is not the one of this init code"
    return deployment


def stale_count(request_class: Type[FeeSystemContractRequest]) -> int:
    """
    Return a request count high enough that, if the system call kept it or
    added it to the excess, the next block's fee would be above the minimum.

    Added to either special value of the excess slot, the count wraps around
    to one or two requests less, which the two extra requests make up for.
    """
    return (
        request_class.target_per_block
        + request_class.get_n_fee_increments(1)[0]
        + 2
    )


def without_code_access_list(predeploy: Address) -> BlockAccessListExpectation:
    """
    Return the block access list of a block whose system call finds no code
    at `predeploy`. The transition tool reads that code outside the tracked
    state, so it leaves the predeploy out of the list. Listing it keeps the
    list from being a second defect of the block.
    """
    return BlockAccessListExpectation().modify(
        lambda bal: bal.with_accounts([predeploy])
    )


def record_storage(
    record: FeeSystemContractRequest, queue_index: int
) -> Dict[int, int]:
    """
    Return the slots the predeploy writes for `record` at `queue_index`: the
    source address, then the public key and `pq_data` in 32-byte words, the
    last one padded with zeros. The signature that follows them in the
    calldata is never stored.
    """
    serialized = bytes(record)
    source, data = serialized[:20], serialized[20:]
    words = data.ljust(32 * (record.slots_per_request - 1), b"\0")
    assert len(words) == 32 * (record.slots_per_request - 1)
    values = [int.from_bytes(source, "big")] + [
        int.from_bytes(words[i : i + 32], "big")
        for i in range(0, len(words), 32)
    ]
    return dict(zip(record.record_slots(queue_index, 1), values, strict=True))


def seeded_records(
    request_class: Type[FeeSystemContractRequest], count: int
) -> List[FeeSystemContractRequest]:
    """
    Return `count` records to put in a predeploy's pre-state, none of them
    from a source that registers in the tests. Each has a source of its own,
    so they all differ, even the builder ones that share a proof.
    """
    return [
        request_class.from_index(index).with_source_address(
            Address(0x5EED0000 + index)
        )
        for index in range(count)
    ]


def queue_storage(
    records: Sequence[FeeSystemContractRequest], *, head: int = 0
) -> Dict[int, int]:
    """
    Return the storage of a queue whose items from `head` on are `records`,
    leaving out the slots that hold zero.
    """
    request_class = type(records[0])
    storage = {
        request_class.queue_head_slot: head,
        request_class.queue_tail_slot: head + len(records),
    }
    for index, record in enumerate(records, start=head):
        storage |= record_storage(record, index)
    return {slot: value for slot, value in storage.items() if value != 0}


def call_results_relay(
    pre: Alloc,
    calls: Sequence[Tuple[Address, bytes, int, bool]],
) -> Tuple[Address, bytes, Storage]:
    """
    Deploy a relay that makes each `(address, calldata, value, succeeds)`
    call in order, reading the calldata from its own, and stores whether it
    succeeded. Return the relay, the transaction data that drives it and its
    expected storage. The result slots start at a canary value, so a call
    expected to fail must have run and stored zero.
    """
    storage = Storage()
    code = Bytecode()
    offset = 0
    for address, calldata, value, succeeds in calls:
        code += Op.CALLDATACOPY(0, offset, len(calldata)) + Op.SSTORE(
            storage.store_next(int(succeeds)),
            Op.CALL(Op.GAS, address, value, 0, len(calldata), 0, 0),
        )
        offset += len(calldata)
    relay = pre.deploy_contract(
        code,
        balance=sum(value for _, _, value, _ in calls),
        storage=storage.canary(),
    )
    data = b"".join(calldata for _, calldata, _, _ in calls)
    return relay, data, storage


def deploy_fee_getter(
    pre: Alloc, predeploy: Address, expected_fee: int
) -> tuple[Address, Storage]:
    """
    Deploy a contract that queries the predeploy's fee and stores whether the
    query succeeded, the size of what it returned and the fee.
    """
    storage = Storage()
    code = (
        Op.SSTORE(
            storage.store_next(1, "query_success"),
            Op.CALL(Op.GAS, predeploy, 0, 0, 0, 0, 32),
        )
        + Op.SSTORE(storage.store_next(32, "return_size"), Op.RETURNDATASIZE)
        + Op.SSTORE(storage.store_next(expected_fee, "fee"), Op.MLOAD(0))
    )
    return pre.deploy_contract(code, storage=storage.canary()), storage
