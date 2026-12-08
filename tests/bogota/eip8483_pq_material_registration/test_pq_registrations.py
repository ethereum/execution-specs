"""
Registration tests for
[EIP-8483: Post-Quantum Material Registration](https://eips.ethereum.org/EIPS/eip-8483).
"""

from typing import Dict, List

import pytest
from execution_testing import (
    Account,
    Address,
    Alloc,
    Block,
    BlockchainTestFiller,
    EIPChecklist,
    Environment,
    FeeSystemContractRequest,
    Fork,
    Header,
    Op,
    ParameterSet,
    PQBuilderRegistrationRequest,
    PQValidatorRegistrationRequest,
    Requests,
    SystemContractInteractionBase,
    SystemContractInteractionContract,
    SystemContractInteractionTransaction,
    Transaction,
    TransactionException,
)

from .helpers import (
    PQRequestClass,
    queue_storage,
    record_storage,
    seeded_records,
    with_both_registrations,
)
from .spec import ref_spec_8483

REFERENCE_SPEC_GIT_PATH = ref_spec_8483.git_path
REFERENCE_SPEC_VERSION = ref_spec_8483.version

pytestmark = [
    pytest.mark.valid_from("Bogota"),
    # The cases assume the predeploys at their genesis state: no balance,
    # an empty queue and the fee at its minimum.
    pytest.mark.execute(
        pytest.mark.skip(reason="Assumes the predeploys' genesis state")
    ),
]

# A bound on the regular gas of a registration, which depends on its proof
# and on the predeploy's bytecode, so the framework can't compute it. It is
# over what any registration takes, and under that plus the state gas of one
# new slot.
REGISTRATION_GAS_BOUND = 200_000


def from_eoa(
    request_class: type[FeeSystemContractRequest], *indices: int
) -> SystemContractInteractionBase:
    """Return one transaction per request, all from one EOA."""
    return SystemContractInteractionTransaction(
        requests=[request_class.from_index(i) for i in indices]
    )


def from_contract(
    request_class: type[FeeSystemContractRequest], *indices: int
) -> SystemContractInteractionBase:
    """Return one transaction that makes every request from a relay."""
    return SystemContractInteractionContract(
        requests=[request_class.from_index(i) for i in indices]
    )


def registration_scenarios() -> List[ParameterSet]:
    """
    Return the queueing scenarios for both request classes, each a list of
    blocks of interactions.
    """
    scenarios: List[ParameterSet] = []
    for cls, name in (
        (PQValidatorRegistrationRequest, "validator"),
        (PQBuilderRegistrationRequest, "builder"),
    ):
        cases = {
            "multiple_from_same_eoa": [[from_eoa(cls, 0, 1, 2)]],
            "multiple_from_different_eoas": [
                [from_eoa(cls, 0), from_eoa(cls, 1)]
            ],
            "multiple_from_contract": [[from_contract(cls, 0, 1, 2)]],
            "from_nested_calls": [
                [
                    SystemContractInteractionContract(
                        requests=[cls.from_index(0), cls.from_index(1)],
                        call_depth=8,
                    )
                ]
            ],
            "eoas_and_contract_interleaved": [
                [from_eoa(cls, 0), from_contract(cls, 1, 2), from_eoa(cls, 3)]
            ],
            "multiple_blocks": [
                [from_eoa(cls, 0)],
                [],
                [from_contract(cls, 1, 2)],
            ],
        }
        call_contexts = EIPChecklist.SystemContract.Test.CallContexts
        marks = {
            "multiple_from_same_eoa": call_contexts.TxEntry(),
            "multiple_from_contract": call_contexts.Normal(),
        }
        scenarios += [
            pytest.param(
                cls,
                interactions,
                id=f"{name}-{case}",
                marks=marks.get(case, ()),
            )
            for case, interactions in cases.items()
        ]
    return scenarios


@pytest.mark.parametrize(
    "request_class,system_contract_interactions_per_block",
    registration_scenarios(),
)
@EIPChecklist.SystemContract.Test.Inputs.Valid()
@EIPChecklist.SystemContract.Test.InputLengths.Static.Correct()
@EIPChecklist.SystemContract.Test.ValueTransfer.Fee.Exact()
def test_registrations(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
    blocks: List[Block],
    included_requests: List[List[FeeSystemContractRequest]],
    request_class: type[FeeSystemContractRequest],
) -> None:
    """
    The system call returns the queued registrations in queue order, with
    `source_address` set to each caller, and the predeploy keeps exactly
    their fees. `test_backlog_drains_first` covers the per-block maximum.
    """
    accepted_value = sum(
        request.value for block in included_requests for request in block
    )
    blockchain_test(
        pre=pre,
        blocks=blocks,
        post={
            request_class.system_contract_address: Account(
                balance=accepted_value
            )
        },
    )


@pytest.mark.pre_alloc_mutable
@pytest.mark.parametrize(
    "first_system_call",
    [
        pytest.param(False, id="zero_excess"),
        pytest.param(True, id="first_system_call"),
    ],
)
@with_both_registrations
@EIPChecklist.SystemContract.Test.Inputs.Boundary()
def test_backlog_drains_first(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
    request_class: PQRequestClass,
    first_system_call: bool,
) -> None:
    """
    A queue holding one more record than the per-block maximum returns the
    maximum in the first block, then the last record and the registrations
    added meanwhile in the next. Once empty, the queue resets its head and
    tail.

    When the backlog comes from before the first system call, that call also
    drops the count of every registration made until then, so the next
    block's fee is the minimum.

    The backlog is in the pre-state, since that many registrations don't fit
    in a block.
    """
    predeploy = request_class.system_contract_address
    max_per_block = request_class.max_per_block
    backlog = seeded_records(request_class, max_per_block + 1)
    storage = queue_storage(backlog)
    if first_system_call:
        # Nothing has reset the count, so it holds the whole backlog.
        excess = request_class.excess_pre_fork
        storage |= {
            request_class.excess_slot: excess,
            request_class.count_slot: len(backlog),
        }
    else:
        excess = 0
    pre.update_account(predeploy, storage=storage)
    fee = request_class.get_fee(excess)
    min_fee = request_class.get_fee(0)

    new_requests = [
        request_class.from_index(i).copy(fee=fee) for i in range(2)
    ]
    interaction = SystemContractInteractionContract(
        requests=new_requests
    ).update_pre(pre)
    relay = interaction.request_source_address
    assert relay is not None
    new_records = [
        request.with_source_address(relay) for request in new_requests
    ]
    late_sender = pre.fund_eoa()
    late_request = request_class.from_index(2).copy(fee=min_fee)
    late_record = late_request.with_source_address(late_sender)

    # The new records follow the backlog in the queue, and the slots of every
    # item keep their values once the queue resets.
    post_storage: Dict[int, int] = {}
    for index, record in enumerate(backlog + new_records + [late_record]):
        post_storage |= record_storage(record, index)

    blockchain_test(
        pre=pre,
        blocks=[
            Block(
                txs=interaction.transactions(),
                header_verify=Header(
                    requests_hash=Requests(*backlog[:max_per_block])
                ),
            ),
            Block(
                txs=[
                    Transaction(
                        sender=late_sender,
                        to=predeploy,
                        value=late_request.value,
                        data=late_request.calldata,
                    )
                ],
                header_verify=Header(
                    requests_hash=Requests(
                        *backlog[max_per_block:], *new_records, late_record
                    )
                ),
            ),
            Block(header_verify=Header(requests_hash=Requests())),
        ],
        post={
            predeploy: Account(
                balance=sum(request.value for request in new_requests)
                + late_request.value,
                storage=post_storage,
            )
        },
    )


@pytest.mark.parametrize(
    "extra_transaction",
    [
        pytest.param(False, id="full_block"),
        pytest.param(
            True, id="one_more_transaction", marks=pytest.mark.exception_test
        ),
    ],
)
@with_both_registrations
@EIPChecklist.SystemContract.Test.ExcessiveGas.BlockGas()
def test_registrations_exhaust_block_state_gas(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
    fork: Fork,
    request_class: type[FeeSystemContractRequest],
    extra_transaction: bool,
) -> None:
    """
    Fill a block with registrations into new slots until the block's state
    gas doesn't admit another, as a block from before the first system call
    can be. They are fewer than the per-block maximum, so the system call
    returns them all. One more registration makes the block invalid.
    """
    predeploy = request_class.system_contract_address
    # The rule doesn't depend on the size of the block, and a small one
    # keeps the fixture small.
    env = Environment(gas_limit=30_000_000)
    # Every word of a record is a slot first set from zero, as are the
    # queue's count and tail slots on the block's first registration.
    slot_state_gas = Op.SSTORE(
        original_value=0, current_value=0, new_value=1
    ).state_cost(fork)
    record_state_gas = request_class.slots_per_request * slot_state_gas
    first_state_gas = 2 * slot_state_gas
    # The bound on a registration's regular gas and the state gas of its
    # slots is all the gas a transaction needs.
    regular_gas = REGISTRATION_GAS_BOUND
    gas_limit = regular_gas + record_state_gas
    # A block admits a transaction while its whole gas limit fits in the
    # state gas still free.
    count = (
        env.gas_limit - first_state_gas - gas_limit
    ) // record_state_gas + 1
    state_gas_used = first_state_gas + count * record_state_gas
    assert state_gas_used + gas_limit > env.gas_limit
    assert count * regular_gas < state_gas_used, "state gas must fill it"
    assert count <= request_class.max_per_block

    sender = pre.fund_eoa()
    # From index 1, since the last slot of the first validator request is
    # zero.
    requests = [
        request_class.from_index(i + 1)
        .copy(fee=fee)
        .with_source_address(sender)
        for i, fee in enumerate(request_class.get_enqueue_fees(count + 1))
    ]
    for index, request in enumerate(requests):
        assert all(record_storage(request, index).values())
    txs = [
        Transaction(
            sender=sender,
            to=predeploy,
            value=request.value,
            data=request.calldata,
            gas_limit=gas_limit + (first_state_gas if index == 0 else 0),
        )
        for index, request in enumerate(requests)
    ]
    header_verify: Header | None
    post: Dict[Address, Account]
    error: TransactionException | None
    if extra_transaction:
        error = TransactionException.GAS_ALLOWANCE_EXCEEDED
        txs[-1].error = error
        header_verify = None
        post = {}
    else:
        error = None
        txs.pop()
        queued = requests[:count]
        header_verify = Header(
            requests_hash=Requests(*queued), gas_used=state_gas_used
        )
        post = {
            predeploy: Account(
                balance=sum(request.value for request in queued)
            )
        }

    blockchain_test(
        genesis_environment=env,
        pre=pre,
        blocks=[
            Block(
                txs=txs,
                # Nothing here asserts a receipt of the registrations; the
                # receipts root still commits to them.
                include_receipts_in_output=False,
                header_verify=header_verify,
                exception=error,
            )
        ],
        post=post,
    )
