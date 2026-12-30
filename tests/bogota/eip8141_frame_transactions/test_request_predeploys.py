"""
Request predeploy tests for
[EIP-8141: Frame Transaction](https://eips.ethereum.org/EIPS/eip-8141).

The EIP-7002 withdrawal, EIP-7251 consolidation and EIP-8282 builder
deposit and exit request contracts queue each request in their storage,
all but the builder deposit contract recording the account that called
them as its source, and the system call at the end of the block reads
the queue into the block's requests. The EIP-6110 deposit contract
instead emits an event for each deposit, numbered with its deposit
count, and the block's deposits are read from the logs of its
receipts, a frame transaction's frames included. A frame transaction
reaches these contracts through its frames, so a request is in the
block exactly when its frame's state changes and logs survive. Every
request here that pays a fee pays the minimum, since no excess is
stored.

The frame's mode decides who calls the contract (§Behavior): "If mode
is `SENDER`: ... Set `caller` to `tx.sender`. If mode is `DEFAULT`,
`VERIFY`, or `PROOF`: Set `caller` to `ENTRY_POINT`." Only a `SENDER`
frame may carry the fee as its value, and a `VERIFY` frame runs
"as a `STATICCALL`, disallowing state manipulation".
"""

from typing import Type

import pytest
from execution_testing import (
    Account,
    Alloc,
    Block,
    BlockchainTestFiller,
    Bytecode,
    Conditional,
    DepositRequest,
    FeeSystemContractRequest,
    Fork,
    Frame,
    FrameOutcome,
    Header,
    Op,
    Requests,
    StateTestFiller,
    SystemContractRequest,
    Transaction,
    TransactionException,
    relay_contract_code,
)

from .spec import Spec, ref_spec_8141

REFERENCE_SPEC_GIT_PATH = ref_spec_8141.git_path
REFERENCE_SPEC_VERSION = ref_spec_8141.version

pytestmark = [
    pytest.mark.valid_from("Bogota"),
    pytest.mark.with_all_system_contract_request_types(
        selector=lambda cls: issubclass(
            cls, (FeeSystemContractRequest, DepositRequest)
        )
    ),
    # The tests expect the predeploys' queues to start empty, which
    # earlier transactions on a live network have already changed.
    pytest.mark.execute(
        pytest.mark.skip(reason="Asserts the state of the shared predeploys")
    ),
]


def request_at(
    request_class: Type[SystemContractRequest], index: int
) -> SystemContractRequest:
    """Build the request at `index`, paying the minimum fee if any."""
    request = request_class.from_index(index)
    if isinstance(request, FeeSystemContractRequest):
        return request.copy(fee=request.min_fee)
    return request


def request_state_gas(
    request: SystemContractRequest, fork: Fork, *, first_in_block: bool
) -> int:
    """
    Return the state gas the contract's writes cost for `request`.

    A deposit writes the deposit count and one branch slot of the
    contract's Merkle tree: the block's first deposit sets both from
    zero, and the second, the only other one these tests make before a
    frame's deposit, sets branch slot 1.
    """
    if isinstance(request, FeeSystemContractRequest):
        return request.enqueue_state_gas(fork, first_in_block=first_in_block)
    slots = 2 if first_in_block else 1
    return slots * Op.SSTORE(new_value=1).state_cost(fork)


def block_requests(*requests: SystemContractRequest) -> Requests:
    """
    Return the block's `requests`, with deposits numbered from zero in
    block order, as the deposit contract numbers them.
    """
    return Requests(
        *(
            request.copy(index=index)
            if isinstance(request, DepositRequest)
            else request
            for index, request in enumerate(requests)
        )
    )


def test_requests_from_sender_and_default_frames(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
    fork: Fork,
    request_class: Type[SystemContractRequest],
) -> None:
    """
    Queue a request from a `SENDER` frame and one from a `DEFAULT` frame
    of the same transaction, which reach the block in frame order.

    A `SENDER` frame calls the contract as the sender and pays the fee
    as its value, so the request records the sender as its source. A
    `DEFAULT` frame calls as the entry point and carries no value, so
    it reaches the contract through a relay that pays the fee, and the
    request records the relay. A contract that records no source, such
    as the builder deposit contract, records neither.
    """
    sender = pre.fund_eoa()
    sender_request = request_at(request_class, 0)
    relay_request = request_at(request_class, 1)
    relay = pre.deploy_contract(
        code=relay_contract_code(
            [relay_request], call_type=Op.CALL, extra_code=Bytecode()
        ),
        balance=relay_request.value,
    )
    sender_state_gas = request_state_gas(
        sender_request, fork, first_in_block=True
    )
    relay_state_gas = request_state_gas(
        relay_request, fork, first_in_block=False
    )

    tx = Transaction(
        sender=sender,
        frames=[
            Frame.verify(),
            Frame.sender(
                target=request_class.system_contract_address,
                value=sender_request.value,
                data=sender_request.calldata,
                pin_gas=False,
                state_gas_limit=sender_state_gas,
                state_gas_used=sender_state_gas,
            ),
            Frame.default(
                target=relay,
                data=relay_request.calldata,
                pin_gas=False,
                state_gas_limit=relay_state_gas,
                state_gas_used=relay_state_gas,
            ),
        ],
    ).resolve_frames(fork)

    blockchain_test(
        pre=pre,
        blocks=[
            Block(
                txs=[tx],
                header_verify=Header(
                    requests_hash=block_requests(
                        sender_request.with_source_address(sender),
                        relay_request.with_source_address(relay),
                    )
                ),
            )
        ],
        post={
            sender: Account(nonce_change=1),
            relay: Account(balance_change=-relay_request.value),
            request_class.system_contract_address: Account(
                balance_change=sender_request.value + relay_request.value
            ),
        },
    )


def test_sponsored_request_records_sender(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
    fork: Fork,
    request_class: Type[SystemContractRequest],
) -> None:
    """
    Queue a request from a sponsored transaction: the payer pays the
    gas, the sender pays the fee, and the request records the sender,
    where the contract records a source.
    """
    sender = pre.fund_eoa()
    payer = pre.fund_eoa()
    request = request_at(request_class, 0)
    state_gas = request_state_gas(request, fork, first_in_block=True)

    tx = Transaction(
        sender=sender,
        frames=[
            Frame.proof(sender),
            Frame.proof(payer),
            Frame.verify(flags=Spec.APPROVE_EXECUTION),
            Frame.verify(flags=Spec.APPROVE_PAYMENT, target=payer),
            Frame.sender(
                target=request_class.system_contract_address,
                value=request.value,
                data=request.calldata,
                pin_gas=False,
                state_gas_limit=state_gas,
                state_gas_used=state_gas,
            ),
        ],
    ).resolve_frames(fork, payer=payer)

    blockchain_test(
        pre=pre,
        blocks=[
            Block(
                txs=[tx],
                header_verify=Header(
                    requests_hash=block_requests(
                        request.with_source_address(sender)
                    )
                ),
            )
        ],
        post={
            sender: Account(nonce_change=1, balance_change=-request.value),
            payer: Account(nonce_change=0),
            request_class.system_contract_address: Account(
                balance_change=request.value
            ),
        },
    )


@pytest.mark.exception_test
def test_request_from_verify_frame(
    state_test: StateTestFiller,
    pre: Alloc,
    request_class: Type[SystemContractRequest],
) -> None:
    """
    Reject a transaction whose `VERIFY` frame runs a relay that pays
    the fee: the frame runs as a `STATICCALL`, so the relay's
    value-bearing `CALL` halts the frame, which makes the transaction
    invalid.
    """
    sender = pre.fund_eoa()
    request = request_at(request_class, 0)
    # The relay halts on its `CALL` before it reaches the contract.
    relay = pre.deploy_contract(
        code=relay_contract_code(
            [request], call_type=Op.CALL, extra_code=Bytecode()
        ),
        balance=request.value,
    )

    tx = Transaction(
        sender=sender,
        frames=[
            Frame.verify(),
            Frame.verify(
                flags=Spec.APPROVE_NONE,
                target=relay,
                data=request.calldata,
            ),
        ],
        error=TransactionException.TYPE_6_INVALID_FRAME_EXECUTION,
    )

    state_test(
        pre=pre,
        tx=tx,
        post={
            sender: Account(nonce_change=0),
            relay: Account(balance_change=0),
        },
    )


@pytest.mark.parametrize(
    "shortfall",
    [
        pytest.param(0, id="exact_budget"),
        pytest.param(1, id="one_gas_short"),
    ],
)
def test_request_frame_state_gas_boundary(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
    fork: Fork,
    request_class: Type[SystemContractRequest],
    shortfall: int,
) -> None:
    """
    Queue a request from a `SENDER` frame whose state budget is exactly
    what the enqueue writes, or one gas short. A frame draws state gas
    from its own budget alone, so one short halts the frame and drops
    the request.
    """
    sender = pre.fund_eoa()
    request = request_at(request_class, 0)
    state_gas = request_state_gas(request, fork, first_in_block=True)

    tx = Transaction(
        sender=sender,
        frames=[
            Frame.verify(),
            Frame.sender(
                target=request_class.system_contract_address,
                value=request.value,
                data=request.calldata,
                pin_gas=shortfall > 0,
                state_gas_limit=state_gas - shortfall,
                state_gas_used=0 if shortfall else state_gas,
                outcome=FrameOutcome.HALT
                if shortfall
                else FrameOutcome.SUCCESS,
            ),
        ],
    ).resolve_frames(fork)

    if shortfall:
        included = []
        fees = 0
    else:
        included = [request.with_source_address(sender)]
        fees = request.value

    blockchain_test(
        pre=pre,
        blocks=[
            Block(
                txs=[tx],
                header_verify=Header(requests_hash=block_requests(*included)),
            )
        ],
        post={
            sender: Account(nonce_change=1),
            request_class.system_contract_address: Account(
                balance_change=fees
            ),
        },
    )


def test_failed_frame_between_requests(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
    fork: Fork,
    request_class: Type[SystemContractRequest],
) -> None:
    """
    Drop the request of a frame that reverts after making it, and keep
    the requests of the frames around it.
    """
    sender = pre.fund_eoa()
    first_request = request_at(request_class, 0)
    reverted_request = request_at(request_class, 1)
    last_request = request_at(request_class, 2)
    # The relay reverts only once its call has paid for the request, so
    # the frame makes the request before the revert drops it.
    reverting_relay = pre.deploy_contract(
        code=relay_contract_code(
            [reverted_request],
            call_type=Op.CALL,
            extra_code=Conditional(
                condition=Op.SELFBALANCE,
                if_true=Op.STOP,
                if_false=Op.REVERT(0, 0),
            ),
        ),
        balance=reverted_request.value,
    )
    first_state_gas = request_state_gas(
        first_request, fork, first_in_block=True
    )
    reverted_state_gas = request_state_gas(
        reverted_request, fork, first_in_block=False
    )
    last_state_gas = request_state_gas(
        last_request, fork, first_in_block=False
    )

    tx = Transaction(
        sender=sender,
        frames=[
            Frame.verify(),
            Frame.sender(
                target=request_class.system_contract_address,
                value=first_request.value,
                data=first_request.calldata,
                pin_gas=False,
                state_gas_limit=first_state_gas,
                state_gas_used=first_state_gas,
            ),
            Frame.sender(
                target=reverting_relay,
                data=reverted_request.calldata,
                pin_gas=False,
                state_gas_limit=reverted_state_gas,
                outcome=FrameOutcome.REVERT,
            ),
            Frame.sender(
                target=request_class.system_contract_address,
                value=last_request.value,
                data=last_request.calldata,
                pin_gas=False,
                state_gas_limit=last_state_gas,
                state_gas_used=last_state_gas,
            ),
        ],
    ).resolve_frames(fork)

    included = [
        first_request.with_source_address(sender),
        last_request.with_source_address(sender),
    ]

    blockchain_test(
        pre=pre,
        blocks=[
            Block(
                txs=[tx],
                header_verify=Header(requests_hash=block_requests(*included)),
            )
        ],
        post={
            sender: Account(nonce_change=1),
            reverting_relay: Account(balance_change=0),
            request_class.system_contract_address: Account(
                balance_change=first_request.value + last_request.value
            ),
        },
    )


@pytest.mark.parametrize(
    "committed",
    [
        pytest.param(True, id="committed"),
        pytest.param(False, id="unrolled"),
    ],
)
def test_request_in_atomic_batch(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
    fork: Fork,
    request_class: Type[SystemContractRequest],
    committed: bool,
) -> None:
    """
    Keep the request queued in an atomic batch only when the batch
    commits. When its last frame reverts, the unroll drops the request
    and the next frame's request is the block's first.
    """
    sender = pre.fund_eoa()
    batch_request = request_at(request_class, 0)
    last_request = request_at(request_class, 1)
    terminator_code = Op.STOP if committed else Op.REVERT(0, 0)
    terminator = pre.deploy_contract(code=terminator_code)
    batch_state_gas = request_state_gas(
        batch_request, fork, first_in_block=True
    )
    last_state_gas = request_state_gas(
        last_request, fork, first_in_block=not committed
    )

    tx = Transaction(
        sender=sender,
        frames=[
            Frame.verify(),
            *Frame.batch(
                Frame.sender(
                    target=request_class.system_contract_address,
                    value=batch_request.value,
                    data=batch_request.calldata,
                    pin_gas=False,
                    state_gas_limit=batch_state_gas,
                    # An unroll zeroes the frame's state gas.
                    state_gas_used=batch_state_gas if committed else 0,
                ),
                Frame.sender(
                    target=terminator,
                    code=terminator_code,
                    outcome=FrameOutcome.SUCCESS
                    if committed
                    else FrameOutcome.REVERT,
                ),
            ),
            Frame.sender(
                target=request_class.system_contract_address,
                value=last_request.value,
                data=last_request.calldata,
                pin_gas=False,
                state_gas_limit=last_state_gas,
                state_gas_used=last_state_gas,
            ),
        ],
    ).resolve_frames(fork)

    if committed:
        included = [
            batch_request.with_source_address(sender),
            last_request.with_source_address(sender),
        ]
        fees = batch_request.value + last_request.value
    else:
        included = [last_request.with_source_address(sender)]
        fees = last_request.value

    blockchain_test(
        pre=pre,
        blocks=[
            Block(
                txs=[tx],
                header_verify=Header(requests_hash=block_requests(*included)),
            )
        ],
        post={
            sender: Account(nonce_change=1),
            request_class.system_contract_address: Account(
                balance_change=fees
            ),
        },
    )


@pytest.mark.parametrize(
    "frame_first",
    [
        pytest.param(True, id="frame_first"),
        pytest.param(False, id="regular_first"),
    ],
)
def test_frame_and_regular_transactions(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
    fork: Fork,
    request_class: Type[SystemContractRequest],
    frame_first: bool,
) -> None:
    """
    Queue a request from a frame transaction and one from a regular
    transaction in the same block: the requests follow transaction
    order, each recording its own transaction's sender where the
    contract records a source.
    """
    frame_sender = pre.fund_eoa()
    regular_sender = pre.fund_eoa()
    frame_request = request_at(request_class, 0)
    regular_request = request_at(request_class, 1)
    frame_state_gas = request_state_gas(
        frame_request, fork, first_in_block=frame_first
    )

    frame_tx = Transaction(
        sender=frame_sender,
        frames=[
            Frame.verify(),
            Frame.sender(
                target=request_class.system_contract_address,
                value=frame_request.value,
                data=frame_request.calldata,
                pin_gas=False,
                state_gas_limit=frame_state_gas,
                state_gas_used=frame_state_gas,
            ),
        ],
    ).resolve_frames(fork)
    regular_tx = Transaction(
        sender=regular_sender,
        to=request_class.system_contract_address,
        value=regular_request.value,
        data=regular_request.calldata,
    )

    frame_included = frame_request.with_source_address(frame_sender)
    regular_included = regular_request.with_source_address(regular_sender)
    if frame_first:
        txs = [frame_tx, regular_tx]
        included = [frame_included, regular_included]
    else:
        txs = [regular_tx, frame_tx]
        included = [regular_included, frame_included]

    blockchain_test(
        pre=pre,
        blocks=[
            Block(
                txs=txs,
                header_verify=Header(requests_hash=block_requests(*included)),
            )
        ],
        post={
            frame_sender: Account(nonce_change=1),
            regular_sender: Account(nonce_change=1),
            request_class.system_contract_address: Account(
                balance_change=frame_request.value + regular_request.value
            ),
        },
    )
