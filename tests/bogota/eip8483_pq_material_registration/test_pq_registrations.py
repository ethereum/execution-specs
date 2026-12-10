"""
Registration tests for
[EIP-8483: Post-Quantum Material Registration](https://eips.ethereum.org/EIPS/eip-8483).
"""

import pytest
from execution_testing import (
    Account,
    Address,
    Alloc,
    BalAccountExpectation,
    BalStorageSlot,
    Block,
    BlockAccessListExpectation,
    BlockchainTestFiller,
    BuilderPQRegistrationRequest,
    EIPChecklist,
    Environment,
    FeeSystemContractRequest,
    Fork,
    Header,
    Op,
    ParameterSet,
    Requests,
    Storage,
    SystemContractInteractionBase,
    SystemContractInteractionContract,
    SystemContractInteractionTransaction,
    Transaction,
    TransactionException,
    TransactionReceipt,
    ValidatorPQRegistrationRequest,
)

from .helpers import (
    PQRequestClass,
    RelayCall,
    deploy_relay,
    queue_storage,
    record_storage,
    registration_logs,
    seeded_records,
    with_both_registrations,
)
from .spec import Spec, ref_spec_8483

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

# A bound on the regular gas of a registration (intrinsic plus leanXMSS
# verification), with headroom for verifier updates while staying below the
# state gas of one record.
REGISTRATION_GAS_BOUND = 300_000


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


def registration_scenarios() -> list[ParameterSet]:
    """
    Return the queueing scenarios for both request classes, each a list of
    blocks of interactions.
    """
    scenarios: list[ParameterSet] = []
    for cls, name in (
        (ValidatorPQRegistrationRequest, "validator"),
        (BuilderPQRegistrationRequest, "builder"),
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
    blocks: list[Block],
    included_requests: list[list[FeeSystemContractRequest]],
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


@with_both_registrations
@EIPChecklist.SystemContract.Test.Inputs.Invalid(exact=True)
@EIPChecklist.SystemContract.Test.Inputs.Invalid.Crypto()
@EIPChecklist.SystemContract.Test.Inputs.Invalid.Corrupted()
def test_invalid_proof_rejected(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
    request_class: type[FeeSystemContractRequest],
) -> None:
    """
    A registration whose proof doesn't verify reverts and writes nothing:
    the same relay's registration with the valid proof is then stored as the
    queue's first item.
    """
    predeploy = request_class.system_contract_address
    fee = request_class.get_fee(0)
    accepted = request_class.from_index(0).copy(fee=fee)
    # Flip one bit of the proof's last path node so the verifier runs in full
    # and only then misses the root.
    rejected = accepted.copy(
        calldata_modifier=lambda data: data[:-1] + bytes([data[-1] ^ 1])
    )
    size = len(accepted.calldata)
    relay_storage = Storage()
    relay_code = (
        Op.CALLDATACOPY(0, 0, size)
        + Op.SSTORE(
            relay_storage.store_next(0, "rejected_success"),
            Op.CALL(Op.GAS, predeploy, fee, 0, size, 0, 0),
        )
        + Op.CALLDATACOPY(0, size, size)
        + Op.SSTORE(
            relay_storage.store_next(1, "accepted_success"),
            Op.CALL(Op.GAS, predeploy, fee, 0, size, 0, 0),
        )
    )
    relay = pre.deploy_contract(
        relay_code, balance=2 * fee, storage=relay_storage.canary()
    )
    data = rejected.calldata + accepted.calldata
    record = accepted.with_source_address(relay)

    blockchain_test(
        pre=pre,
        blocks=[
            Block(
                txs=[Transaction(sender=pre.fund_eoa(), to=relay, data=data)],
                header_verify=Header(requests_hash=Requests(record)),
            )
        ],
        post={
            relay: Account(storage=relay_storage, balance=fee),
            predeploy: Account(balance=fee, storage=record_storage(record, 0)),
        },
    )


@pytest.mark.pre_alloc_mutable
@with_both_registrations
@EIPChecklist.SystemContract.Test.ValueTransfer.Fee.Under()
def test_fixed_fee_beyond_target(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
    request_class: PQRequestClass,
) -> None:
    """
    While `excess_pre_fork` is stored, every registration pays exactly the
    fixed fee, also past the per-block target: one wei less reverts, an
    overpayment is kept in full, and the fee getter returns the fixed fee
    and rejects any value.
    """
    predeploy = request_class.system_contract_address
    fixed_fee = request_class.pre_fork_fee
    assert fixed_fee is not None
    # A block's worth of registrations is already counted, so each one here
    # is past the target and would raise a dynamic fee.
    pre.update_account(
        predeploy,
        storage={
            request_class.excess_slot: request_class.excess_pre_fork,
            request_class.count_slot: request_class.target_per_block,
        },
    )
    requests = [
        request_class.from_index(0).copy(fee=fixed_fee),
        request_class.from_index(1).copy(fee=fixed_fee),
        request_class.from_index(2).copy(fee=2 * fixed_fee),
    ]
    address, made = deploy_relay(
        pre,
        predeploy,
        RelayCall(b"", 0, success=True, fee=fixed_fee),
        *(
            RelayCall(b"", value, success=False, fee=0)
            for value in (1, 2, fixed_fee, 10**18)
        ),
        RelayCall(requests[0].calldata, fixed_fee, success=True),
        RelayCall(requests[1].calldata, fixed_fee - 1, success=False),
        RelayCall(requests[1].calldata, fixed_fee, success=True),
        RelayCall(requests[2].calldata, 2 * fixed_fee, success=True),
    )
    records = [request.with_source_address(address) for request in requests]
    paid = sum(request.value for request in requests)

    blockchain_test(
        pre=pre,
        blocks=[
            Block(
                txs=[
                    Transaction(
                        sender=pre.fund_eoa(),
                        to=address,
                        data=made.calldata,
                        expected_receipt=TransactionReceipt(
                            logs=registration_logs(predeploy, *records)
                        ),
                    )
                ],
                header_verify=Header(requests_hash=Requests(*records)),
            )
        ],
        post={
            address: Account(storage=made.storage, balance=made.kept),
            # The first system call starts the excess and the count from zero
            # and empties the queue, which leaves the records' slots behind.
            predeploy: Account(
                balance=paid,
                storage={
                    slot: value
                    for index, record in enumerate(records)
                    for slot, value in record_storage(record, index).items()
                },
            ),
        },
    )


@pytest.mark.pre_alloc_mutable
@with_both_registrations
def test_excess_below_pre_fork(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
    request_class: PQRequestClass,
) -> None:
    """
    An excess one below `excess_pre_fork` is an excess like any other, not
    the sentinel of the fixed fee: computing its fee takes more gas than a
    call has, and the system call lowers it by the target instead of
    starting from zero.
    """
    predeploy = request_class.system_contract_address
    assert request_class.excess_pre_fork is not None
    excess = request_class.excess_pre_fork - 1
    pre.update_account(predeploy, storage={request_class.excess_slot: excess})
    getter_gas = 1_000_000
    storage = Storage()
    # A call that runs out of gas uses all it was given, and one that
    # reverts leaves most of it.
    code = (
        Op.MSTORE(0, Op.GAS)
        + Op.SSTORE(
            storage.store_next(0, "getter_success"),
            Op.CALL(getter_gas, predeploy, 0, 0, 0, 0, 0),
        )
        + Op.SSTORE(
            storage.store_next(1, "getter_out_of_gas"),
            Op.GT(Op.SUB(Op.MLOAD(0), Op.GAS), getter_gas),
        )
    )
    address = pre.deploy_contract(code, storage=storage.canary())

    blockchain_test(
        pre=pre,
        blocks=[
            Block(
                txs=[Transaction(sender=pre.fund_eoa(), to=address)],
                header_verify=Header(requests_hash=Requests()),
            )
        ],
        post={
            address: Account(storage=storage),
            predeploy: Account(
                storage={
                    request_class.excess_slot: excess
                    - request_class.target_per_block
                }
            ),
        },
    )


@pytest.mark.pre_alloc_mutable
@with_both_registrations
@pytest.mark.parametrize("paid", ["fee", "one_wei_over_fee"])
def test_registration_inhibited(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
    request_class: PQRequestClass,
    paid: str,
) -> None:
    """
    A registration to a predeploy whose queue is disabled reverts and queues
    nothing, even when it pays the fee or one wei over it; the end-of-block
    system call clears the inhibitor, and the same registration in the next
    block is queued and dequeued.
    """
    predeploy = request_class.system_contract_address
    pre.update_account(
        predeploy,
        storage={request_class.excess_slot: Spec.EXCESS_INHIBITOR},
    )
    fee = request_class.get_fee(0)
    # Paying less than the fee reverts whether the queue is disabled or not.
    if paid == "fee":
        inhibited_value = fee
    elif paid == "one_wei_over_fee":
        inhibited_value = fee + 1
    else:
        raise ValueError(f"unknown payment {paid}")
    request = request_class.from_index(0).copy(fee=fee)
    inhibited_relay, inhibited = deploy_relay(
        pre,
        predeploy,
        RelayCall(request.calldata, inhibited_value, success=False),
    )
    cleared_relay, cleared = deploy_relay(
        pre, predeploy, RelayCall(request.calldata, fee, success=True)
    )
    record = request.with_source_address(cleared_relay)
    sender = pre.fund_eoa()

    blockchain_test(
        pre=pre,
        blocks=[
            Block(
                txs=[
                    Transaction(
                        sender=sender,
                        to=inhibited_relay,
                        data=inhibited.calldata,
                        expected_receipt=TransactionReceipt(logs=[]),
                    )
                ],
                header_verify=Header(requests_hash=Requests()),
            ),
            Block(
                txs=[
                    Transaction(
                        sender=sender,
                        to=cleared_relay,
                        data=cleared.calldata,
                        expected_receipt=TransactionReceipt(
                            logs=registration_logs(predeploy, record)
                        ),
                    )
                ],
                header_verify=Header(requests_hash=Requests(record)),
            ),
        ],
        post={
            # The reverted call keeps its value.
            inhibited_relay: Account(
                storage=inhibited.storage, balance=inhibited.kept
            ),
            cleared_relay: Account(storage=cleared.storage, balance=0),
            # The excess is back to zero, and the dequeue leaves the record's
            # slots behind.
            predeploy: Account(balance=fee, storage=record_storage(record, 0)),
        },
    )


@pytest.mark.pre_alloc_mutable
@with_both_registrations
@EIPChecklist.SystemContract.Test.Inputs.Boundary()
def test_backlog_drains_first(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
    request_class: PQRequestClass,
) -> None:
    """
    A pre-fork queue holding one more record than the per-block maximum
    returns the maximum in the first block, then the last record and the
    registrations added meanwhile in the next, and resets its head and tail
    once empty.

    The first system call also replaces `excess_pre_fork` with zero and drops
    the pre-fork count, so the next block's fee is the minimum. The backlog
    is seeded in pre-state since that many registrations don't fit in a block.
    """
    predeploy = request_class.system_contract_address
    max_per_block = request_class.max_per_block
    backlog = seeded_records(request_class, max_per_block + 1)
    excess = request_class.excess_pre_fork
    # Nothing has reset the count before the fork, so it holds the backlog.
    storage = queue_storage(backlog) | {
        request_class.excess_slot: excess,
        request_class.count_slot: len(backlog),
    }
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

    blockchain_test(
        pre=pre,
        blocks=[
            Block(
                txs=interaction.transactions(),
                header_verify=Header(
                    requests_hash=Requests(*backlog[:max_per_block])
                ),
                # The first system call resets `excess_pre_fork` and the
                # above-target pre-fork count to zero.
                expected_block_access_list=BlockAccessListExpectation(
                    account_expectations={
                        predeploy: BalAccountExpectation(
                            storage_changes=[
                                BalStorageSlot.from_changes(
                                    request_class.excess_slot, (2, 0)
                                ),
                                BalStorageSlot.from_changes(
                                    request_class.count_slot, (2, 0)
                                ),
                            ]
                        )
                    }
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
                # Draining the queue resets both head and tail to zero.
                expected_block_access_list=BlockAccessListExpectation(
                    account_expectations={
                        predeploy: BalAccountExpectation(
                            storage_changes=[
                                BalStorageSlot.from_changes(
                                    request_class.queue_head_slot, (2, 0)
                                ),
                                BalStorageSlot.from_changes(
                                    request_class.queue_tail_slot, (2, 0)
                                ),
                            ]
                        )
                    }
                ),
            ),
            Block(header_verify=Header(requests_hash=Requests())),
        ],
        post={
            predeploy: Account(
                balance=sum(request.value for request in new_requests)
                + late_request.value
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
    Fill a block with registrations into new slots until its state gas
    doesn't admit another. One more registration makes the block invalid.
    """
    predeploy = request_class.system_contract_address
    # Every word of a record is a slot first set from zero, as are the
    # queue's count and tail slots on the block's first registration.
    slot_state_gas = Op.SSTORE(
        original_value=0, current_value=0, new_value=1
    ).state_cost(fork)
    record_state_gas = request_class.slots_per_request * slot_state_gas
    first_state_gas = 2 * slot_state_gas
    regular_gas = REGISTRATION_GAS_BOUND
    gas_limit = regular_gas + record_state_gas
    # Size the block to admit three registrations exactly on state gas while
    # keeping enough regular gas capacity for a fourth, so only state gas
    # rejects the extra transaction.
    count = 3
    block_gas_limit = (
        first_state_gas + (count - 1) * record_state_gas + gas_limit
    )
    state_gas_used = first_state_gas + count * record_state_gas
    assert state_gas_used + gas_limit > block_gas_limit
    assert count * regular_gas + gas_limit <= block_gas_limit, (
        "state gas, not execution gas, must reject the extra transaction"
    )
    assert count <= request_class.max_per_block
    env = Environment(gas_limit=block_gas_limit)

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
    post: dict[Address, Account]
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
