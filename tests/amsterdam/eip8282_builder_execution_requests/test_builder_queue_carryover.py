"""Check the independent builder deposit and exit queues under EIP-8282."""

import pytest
from execution_testing import (
    Account,
    Alloc,
    BalAccountExpectation,
    Block,
    BlockAccessListExpectation,
    BlockchainTestFiller,
    BuilderDepositRequest,
    BuilderExitRequest,
    FeeSystemContractRequest,
    SystemContractInteractionContract,
    SystemContractRequest,
)
from execution_testing.checklists import EIPChecklist

from .helpers import slot_changes
from .spec import ref_spec_8282

REFERENCE_SPEC_GIT_PATH = ref_spec_8282.git_path
REFERENCE_SPEC_VERSION = ref_spec_8282.version

DEPOSIT_LIMIT = BuilderDepositRequest.max_per_block
EXIT_LIMIT = BuilderExitRequest.max_per_block

BuilderQueues = dict[type[FeeSystemContractRequest], int]


@pytest.fixture
def builder_queues(deposits: int, exits: int) -> BuilderQueues:
    """Return each queue's initial batch size in transaction order."""
    return {BuilderDepositRequest: deposits, BuilderExitRequest: exits}


@pytest.fixture
def system_contract_interactions_per_block(
    builder_queues: BuilderQueues,
) -> list[list[SystemContractInteractionContract]]:
    """Reverse the relays in block two and retry each underpaid request."""
    return [
        [
            SystemContractInteractionContract(
                requests=[kind.from_index(i) for i in range(1, count + 1)]
            )
            for kind, count in builder_queues.items()
        ],
        [
            SystemContractInteractionContract(
                requests=[
                    # One wei below the fee set by block one's excess.
                    kind.from_index(0).copy(
                        fee=kind.get_fee(kind.get_excess(0, count)) - 1,
                        valid=False,
                    ),
                    kind.from_index(0),
                ]
            )
            for kind, count in reversed(builder_queues.items())
        ],
    ]


@pytest.mark.valid_from("Amsterdam")
@pytest.mark.execute(pytest.mark.skip(reason="Requires empty builder queues"))
@pytest.mark.parametrize(
    "deposits,exits",
    [
        pytest.param(DEPOSIT_LIMIT, EXIT_LIMIT, id="both_at_limit"),
        pytest.param(DEPOSIT_LIMIT + 1, EXIT_LIMIT - 1, id="deposit_backlog"),
        pytest.param(DEPOSIT_LIMIT - 1, EXIT_LIMIT + 1, id="exit_backlog"),
        pytest.param(DEPOSIT_LIMIT + 1, EXIT_LIMIT + 1, id="both_backlogs"),
    ],
)
@EIPChecklist.SystemContract.Test.Inputs.Valid()
@EIPChecklist.SystemContract.Test.ValueTransfer.Fee.Under()
@EIPChecklist.SystemContract.Test.ValueTransfer.Fee.Exact()
def test_builder_queue_carryover(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
    blocks: list[Block],
    included_requests: list[list[SystemContractRequest]],
    builder_queues: BuilderQueues,
) -> None:
    """
    Drain each builder queue in FIFO order up to its own limit.

    Spare capacity in one queue cannot clear the other's backlog.
    Only the retry at the fee set by block one may join each queue.
    """
    # The blocks fixture verifies request hashes and appends an empty
    # block. Neither queue should need a third dequeue.
    assert len(blocks) == 3
    requests = [r for batch in included_requests for r in batch]
    system_call = len(blocks[1].txs) + 1
    bal = BlockAccessListExpectation()
    post = {}
    for index, kind in enumerate(reversed(builder_queues), start=1):
        # A drained queue restarts at zero. A pending request stays ahead
        # of the new one without counting towards excess a second time.
        count = builder_queues[kind]
        tail = count + 1 if count > kind.max_per_block else 1
        previous_excess = kind.get_excess(0, count)
        excess = kind.get_excess(previous_excess, 1)
        address = kind.system_contract_address
        bal.account_expectations[address] = BalAccountExpectation(
            storage_changes=[
                slot_changes(kind.excess_slot, (system_call, excess)),
                slot_changes(kind.count_slot, (index, 1), (system_call, 0)),
                slot_changes(
                    kind.queue_tail_slot, (index, tail), (system_call, 0)
                ),
            ],
        )
        post[address] = Account(
            balance=sum(r.value for r in requests if isinstance(r, kind))
        )
    blocks[1].expected_block_access_list = bal
    blockchain_test(pre=pre, blocks=blocks, post=post)
