"""
Deposit log tests for
[EIP-8141: Frame Transaction](https://eips.ethereum.org/EIPS/eip-8141).

The block's deposits are read from the deposit contract's events in
the logs of its receipts. A frame transaction's receipt holds the logs
of each frame (`[status, gas_used, logs]`), so the deposits follow
transaction order, then frame order, then the order of the events in
a frame. `test_request_predeploys.py` runs the request tests over the
deposit contract; these tests cover what only reading logs can get
wrong.

A deposit writes the deposit count and one branch slot of the
contract's Merkle tree. From an empty contract, the first deposit sets
both slots from zero, the second sets branch slot 1, the third
rewrites branch slot 0 and the fourth sets branch slot 2, so each
frame's state budget is a count of slot creations.
"""

import pytest
from execution_testing import (
    Account,
    Alloc,
    AuthorizationTuple,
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

from .helpers import blob_versioned_hashes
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


def test_deposits_in_one_frame(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
    fork: Fork,
) -> None:
    """
    Make two deposits from one frame, through a relay: they reach the
    block in the order the frame's logs hold them.
    """
    sender = pre.fund_eoa()
    deposits = [DepositRequest.from_index(0), DepositRequest.from_index(1)]
    deposited = sum(deposit.value for deposit in deposits)
    relay = pre.deploy_contract(
        code=relay_contract_code(
            deposits, call_type=Op.CALL, extra_code=Bytecode()
        ),
        balance=deposited,
    )
    # The first deposit sets the count and branch slot 0, the second
    # branch slot 1.
    state_gas = 3 * Op.SSTORE(new_value=1).state_cost(fork)

    tx = Transaction(
        sender=sender,
        frames=[
            Frame.verify(),
            Frame.default(
                target=relay,
                data=b"".join(deposit.calldata for deposit in deposits),
                pin_gas=False,
                state_gas_limit=state_gas,
                state_gas_used=state_gas,
            ),
        ],
    ).resolve_frames(fork)

    blockchain_test(
        pre=pre,
        blocks=[
            Block(
                txs=[tx],
                header_verify=Header(requests_hash=Requests(*deposits)),
            )
        ],
        post={
            sender: Account(nonce_change=1),
            relay: Account(balance_change=-deposited),
            DepositRequest.system_contract_address: Account(
                balance_change=deposited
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
def test_deposits_around_atomic_batch(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
    fork: Fork,
    committed: bool,
) -> None:
    """
    Deposit before an atomic batch, from its first two frames and after
    it. When the batch's last frame reverts, the unroll drops the logs
    of both batch deposits, keeps the deposit before the batch, and
    restores the deposit count, so the last deposit takes index 1.
    """
    sender = pre.fund_eoa()
    before = DepositRequest.from_index(0)
    batch_deposits = [
        DepositRequest.from_index(1),
        DepositRequest.from_index(2),
    ]
    last = DepositRequest.from_index(3).copy(index=3 if committed else 1)
    terminator_code = Op.STOP if committed else Op.REVERT(0, 0)
    terminator = pre.deploy_contract(code=terminator_code)
    sstore_state_gas = Op.SSTORE(new_value=1).state_cost(fork)

    tx = Transaction(
        sender=sender,
        frames=[
            Frame.verify(),
            Frame.sender(
                target=DepositRequest.system_contract_address,
                value=before.value,
                data=before.calldata,
                pin_gas=False,
                state_gas_limit=2 * sstore_state_gas,
                state_gas_used=2 * sstore_state_gas,
            ),
            *Frame.batch(
                Frame.sender(
                    target=DepositRequest.system_contract_address,
                    value=batch_deposits[0].value,
                    data=batch_deposits[0].calldata,
                    pin_gas=False,
                    state_gas_limit=sstore_state_gas,
                    # An unroll zeroes the frame's state gas.
                    state_gas_used=sstore_state_gas if committed else 0,
                ),
                # The third deposit rewrites branch slot 0.
                Frame.sender(
                    target=DepositRequest.system_contract_address,
                    value=batch_deposits[1].value,
                    data=batch_deposits[1].calldata,
                    pin_gas=False,
                    state_gas_limit=0,
                ),
                Frame.sender(
                    target=terminator,
                    code=terminator_code,
                    outcome=FrameOutcome.SUCCESS
                    if committed
                    else FrameOutcome.REVERT,
                ),
            ),
            # Branch slot 2 when the batch commits, else branch slot 1
            # again.
            Frame.sender(
                target=DepositRequest.system_contract_address,
                value=last.value,
                data=last.calldata,
                pin_gas=False,
                state_gas_limit=sstore_state_gas,
                state_gas_used=sstore_state_gas,
            ),
        ],
    ).resolve_frames(fork)

    included = [before, *batch_deposits, last] if committed else [before, last]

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
                balance_change=sum(deposit.value for deposit in included)
            ),
        },
    )


@pytest.mark.with_all_tx_types(selector=lambda tx_type: tx_type != 6)
def test_frame_and_typed_transactions(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
    fork: Fork,
    tx_type: int,
) -> None:
    """
    Deposit from a regular transaction of each type and then from a
    frame transaction in the same block: the deposits follow
    transaction order, whatever the regular transaction's receipt type.
    """
    regular_sender = pre.fund_eoa()
    frame_sender = pre.fund_eoa()
    regular_deposit = DepositRequest.from_index(0)
    frame_deposit = DepositRequest.from_index(1)
    # The block's second deposit sets branch slot 1.
    frame_state_gas = Op.SSTORE(new_value=1).state_cost(fork)

    regular_tx = Transaction(
        ty=tx_type,
        sender=regular_sender,
        to=DepositRequest.system_contract_address,
        value=regular_deposit.value,
        data=regular_deposit.calldata,
        blob_versioned_hashes=blob_versioned_hashes(1)
        if tx_type == 3
        else None,
        authorization_list=[
            AuthorizationTuple(
                address=pre.deploy_contract(code=Op.STOP),
                signer=pre.fund_eoa(),
            )
        ]
        if tx_type == 4
        else None,
    )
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

    blockchain_test(
        pre=pre,
        blocks=[
            Block(
                txs=[regular_tx, frame_tx],
                header_verify=Header(
                    requests_hash=Requests(regular_deposit, frame_deposit)
                ),
            )
        ],
        post={
            regular_sender: Account(nonce_change=1),
            frame_sender: Account(nonce_change=1),
            DepositRequest.system_contract_address: Account(
                balance_change=regular_deposit.value + frame_deposit.value
            ),
        },
    )
