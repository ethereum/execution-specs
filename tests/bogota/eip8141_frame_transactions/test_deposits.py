"""
Deposit tests for
[EIP-8141: Frame Transaction](https://eips.ethereum.org/EIPS/eip-8141).

The EIP-6110 deposit contract emits an event for each deposit, and the
block's deposit requests are read from the logs of its receipts. A
frame transaction's receipt holds the logs of each frame
(`[status, gas_used, logs]`), so a deposit is in the block exactly when
its frame's logs are kept, in transaction order and then frame order.
The contract numbers each deposit with its deposit count, which a
dropped deposit leaves unchanged.

A deposit writes the count and one branch slot of the contract's
Merkle tree. From an empty contract, the first deposit sets both slots
from zero and the second sets branch slot 1, so each frame's state
budget is one or two slot creations.

Only a `SENDER` frame may carry the deposit as its value, and a
`VERIFY` frame runs "as a `STATICCALL`, disallowing state
manipulation", so it cannot deposit.
"""

import pytest
from execution_testing import (
    Account,
    Alloc,
    Block,
    BlockchainTestFiller,
    Bytecode,
    DepositRequest,
    Fork,
    Frame,
    FrameOutcome,
    Header,
    Op,
    Requests,
    Transaction,
    relay_contract_code,
)

from .spec import ref_spec_8141

REFERENCE_SPEC_GIT_PATH = ref_spec_8141.git_path
REFERENCE_SPEC_VERSION = ref_spec_8141.version

pytestmark = [
    pytest.mark.valid_from("Bogota"),
    # The tests expect the deposit contract to start empty, which earlier
    # deposits on a live network have already changed.
    pytest.mark.execute(
        pytest.mark.skip(reason="Asserts the state of the deposit contract")
    ),
]


def test_deposits_from_sender_and_default_frames(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
    fork: Fork,
) -> None:
    """
    Deposit from a `SENDER` frame and from a `DEFAULT` frame of the same
    transaction, which reach the block in frame order.

    A `SENDER` frame pays the deposit as its value. A `DEFAULT` frame
    carries no value, so it deposits through a relay that pays it.
    """
    sender = pre.fund_eoa()
    sender_deposit = DepositRequest.from_index(0)
    relay_deposit = DepositRequest.from_index(1)
    relay = pre.deploy_contract(
        code=relay_contract_code(
            [relay_deposit], call_type=Op.CALL, extra_code=Bytecode()
        ),
        balance=relay_deposit.value,
    )
    sstore_state_gas = Op.SSTORE(new_value=1).state_cost(fork)

    tx = Transaction(
        sender=sender,
        frames=[
            Frame.verify(),
            Frame.sender(
                target=DepositRequest.system_contract_address,
                value=sender_deposit.value,
                data=sender_deposit.calldata,
                pin_gas=False,
                state_gas_limit=2 * sstore_state_gas,
                state_gas_used=2 * sstore_state_gas,
            ),
            Frame.default(
                target=relay,
                data=relay_deposit.calldata,
                pin_gas=False,
                state_gas_limit=sstore_state_gas,
                state_gas_used=sstore_state_gas,
            ),
        ],
    ).resolve_frames(fork)

    blockchain_test(
        pre=pre,
        blocks=[
            Block(
                txs=[tx],
                header_verify=Header(
                    requests_hash=Requests(sender_deposit, relay_deposit)
                ),
            )
        ],
        post={
            sender: Account(nonce_change=1),
            relay: Account(balance_change=-relay_deposit.value),
            DepositRequest.system_contract_address: Account(
                balance_change=sender_deposit.value + relay_deposit.value
            ),
        },
    )


def test_failed_frame_between_deposits(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
    fork: Fork,
) -> None:
    """
    Drop the deposit of a frame that reverts after making it, and keep
    the deposits of the frames around it. The revert also restores the
    deposit count, so the last deposit takes the reverted one's index.
    """
    sender = pre.fund_eoa()
    first_deposit = DepositRequest.from_index(0)
    reverted_deposit = DepositRequest.from_index(1)
    last_deposit = DepositRequest.from_index(2).copy(index=1)
    reverting_relay = pre.deploy_contract(
        code=relay_contract_code(
            [reverted_deposit], call_type=Op.CALL, extra_code=Op.REVERT(0, 0)
        ),
        balance=reverted_deposit.value,
    )
    sstore_state_gas = Op.SSTORE(new_value=1).state_cost(fork)

    tx = Transaction(
        sender=sender,
        frames=[
            Frame.verify(),
            Frame.sender(
                target=DepositRequest.system_contract_address,
                value=first_deposit.value,
                data=first_deposit.calldata,
                pin_gas=False,
                state_gas_limit=2 * sstore_state_gas,
                state_gas_used=2 * sstore_state_gas,
            ),
            Frame.sender(
                target=reverting_relay,
                data=reverted_deposit.calldata,
                pin_gas=False,
                state_gas_limit=sstore_state_gas,
                outcome=FrameOutcome.REVERT,
            ),
            Frame.sender(
                target=DepositRequest.system_contract_address,
                value=last_deposit.value,
                data=last_deposit.calldata,
                pin_gas=False,
                state_gas_limit=sstore_state_gas,
                state_gas_used=sstore_state_gas,
            ),
        ],
    ).resolve_frames(fork)

    blockchain_test(
        pre=pre,
        blocks=[
            Block(
                txs=[tx],
                header_verify=Header(
                    requests_hash=Requests(first_deposit, last_deposit)
                ),
            )
        ],
        post={
            sender: Account(nonce_change=1),
            reverting_relay: Account(balance_change=0),
            DepositRequest.system_contract_address: Account(
                balance_change=first_deposit.value + last_deposit.value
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
def test_deposit_in_atomic_batch(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
    fork: Fork,
    committed: bool,
) -> None:
    """
    Keep the deposit made in an atomic batch only when the batch
    commits. When its last frame reverts, the unroll empties the
    deposit frame's logs and restores the deposit count, so the next
    frame's deposit is the block's first, with index 0.
    """
    sender = pre.fund_eoa()
    batch_deposit = DepositRequest.from_index(0)
    last_deposit = DepositRequest.from_index(1).copy(
        index=1 if committed else 0
    )
    terminator_code = Op.STOP if committed else Op.REVERT(0, 0)
    terminator = pre.deploy_contract(code=terminator_code)
    sstore_state_gas = Op.SSTORE(new_value=1).state_cost(fork)
    # After the unroll, the last deposit sets the count from zero again.
    last_state_gas = sstore_state_gas if committed else 2 * sstore_state_gas

    tx = Transaction(
        sender=sender,
        frames=[
            Frame.verify(),
            *Frame.batch(
                Frame.sender(
                    target=DepositRequest.system_contract_address,
                    value=batch_deposit.value,
                    data=batch_deposit.calldata,
                    pin_gas=False,
                    state_gas_limit=2 * sstore_state_gas,
                    # An unroll zeroes the frame's state gas.
                    state_gas_used=2 * sstore_state_gas if committed else 0,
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
                target=DepositRequest.system_contract_address,
                value=last_deposit.value,
                data=last_deposit.calldata,
                pin_gas=False,
                state_gas_limit=last_state_gas,
                state_gas_used=last_state_gas,
            ),
        ],
    ).resolve_frames(fork)

    if committed:
        included = [batch_deposit, last_deposit]
        deposited = batch_deposit.value + last_deposit.value
    else:
        included = [last_deposit]
        deposited = last_deposit.value

    blockchain_test(
        pre=pre,
        blocks=[
            Block(
                txs=[tx],
                header_verify=Header(requests_hash=Requests(*included)),
            )
        ],
        post={
            sender: Account(nonce_change=1),
            DepositRequest.system_contract_address: Account(
                balance_change=deposited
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
    frame_first: bool,
) -> None:
    """
    Deposit from a frame transaction and from a regular transaction in
    the same block: the deposits follow transaction order.
    """
    frame_sender = pre.fund_eoa()
    regular_sender = pre.fund_eoa()
    frame_deposit = DepositRequest.from_index(0).copy(
        index=0 if frame_first else 1
    )
    regular_deposit = DepositRequest.from_index(1).copy(
        index=1 if frame_first else 0
    )
    sstore_state_gas = Op.SSTORE(new_value=1).state_cost(fork)
    # The block's first deposit also sets the count from zero.
    frame_state_gas = (2 if frame_first else 1) * sstore_state_gas

    frame_tx = Transaction(
        sender=frame_sender,
        frames=[
            Frame.verify(),
            Frame.sender(
                target=DepositRequest.system_contract_address,
                value=frame_deposit.value,
                data=frame_deposit.calldata,
                pin_gas=False,
                state_gas_limit=frame_state_gas,
                state_gas_used=frame_state_gas,
            ),
        ],
    ).resolve_frames(fork)
    regular_tx = Transaction(
        sender=regular_sender,
        to=DepositRequest.system_contract_address,
        value=regular_deposit.value,
        data=regular_deposit.calldata,
    )

    if frame_first:
        txs = [frame_tx, regular_tx]
        included = [frame_deposit, regular_deposit]
    else:
        txs = [regular_tx, frame_tx]
        included = [regular_deposit, frame_deposit]

    blockchain_test(
        pre=pre,
        blocks=[
            Block(
                txs=txs,
                header_verify=Header(requests_hash=Requests(*included)),
            )
        ],
        post={
            frame_sender: Account(nonce_change=1),
            regular_sender: Account(nonce_change=1),
            DepositRequest.system_contract_address: Account(
                balance_change=frame_deposit.value + regular_deposit.value
            ),
        },
    )
