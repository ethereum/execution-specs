"""
Tests of the system address in
[EIP-8141: Frame Transaction](https://eips.ethereum.org/EIPS/eip-8141).

The system address is the caller of the block's system calls. A frame
transaction can name it as its sender, its payer or a frame's target.
"""

from typing import Dict, List, Type

import pytest
from execution_testing import (
    Account,
    Address,
    Alloc,
    BalAccountExpectation,
    BalBalanceChange,
    BalNonceChange,
    BalStorageChange,
    BalStorageSlot,
    Block,
    BlockAccessListExpectation,
    BlockchainTestFiller,
    Environment,
    FeeSystemContractRequest,
    Fork,
    Frame,
    Hash,
    Header,
    Op,
    Requests,
    StateTestFiller,
    Transaction,
    TransactionException,
)

from tests.amsterdam.eip7708_eth_transfer_logs.spec import transfer_log
from tests.cancun.eip4788_beacon_root.spec import Spec as Spec4788
from tests.prague.eip2935_historical_block_hashes_from_state.spec import (
    Spec as Spec2935,
)

from .helpers import APPROVE_ALL, BASE_FEE, SYSTEM_ADDRESS
from .spec import Spec, ref_spec_8141

REFERENCE_SPEC_GIT_PATH = ref_spec_8141.git_path
REFERENCE_SPEC_VERSION = ref_spec_8141.version

pytestmark = pytest.mark.valid_from("Bogota")

FUNDS = 10**18
"""Balance of the system address, or of the sender standing in for it."""

SLOT_EXECUTED = 0x01
"""Storage slot the body frame's target writes when it runs."""

SYSTEM_CONTRACT_FRAME_GAS = 500_000
"""Execution gas budget of a frame calling a system contract."""

BLOCK_NUMBER = 1
"""Number of the block the system contract tests build."""

BLOCK_TIMESTAMP = 0x1000
"""Timestamp of the block the system contract tests build."""

HEADER_BEACON_ROOT = Hash(0x11)
"""Parent beacon block root the block's header carries."""

FRAME_WORD = Hash(0x42)
"""Word a frame hands a system contract to store."""

TRANSFER_VALUE = 10**15
"""Value a frame transfers to the system address."""


@pytest.mark.exception_test
@pytest.mark.parametrize(
    "route",
    [
        "default_code",
        "sender_frame_first",
        "proof_of_another_key",
        "sponsor_approves_payment",
    ],
)
def test_codeless_system_address_sender(
    state_test: StateTestFiller,
    pre: Alloc,
    route: str,
) -> None:
    """
    Reject a frame transaction sent from the system address while it
    holds no code, whichever frames try to approve it.
    """
    pre.fund_address(SYSTEM_ADDRESS, amount=FUNDS)
    other = pre.fund_eoa()
    target = pre.deploy_contract(code=Op.SSTORE(SLOT_EXECUTED, 1) + Op.STOP)
    body = Frame.sender(target=target)

    if route == "default_code":
        frames = [Frame.verify(), body]
    elif route == "sender_frame_first":
        frames = [body]
    elif route == "proof_of_another_key":
        frames = [Frame.proof(other), Frame.verify(), body]
    elif route == "sponsor_approves_payment":
        frames = [
            Frame.proof(other),
            Frame.verify(flags=Spec.APPROVE_PAYMENT, target=other),
            body,
        ]
    else:
        raise ValueError(f"unknown route: {route}")

    tx = Transaction(
        sender=SYSTEM_ADDRESS,
        frames=frames,
        error=TransactionException.TYPE_6_INVALID_FRAME_EXECUTION,
    )

    state_test(
        pre=pre,
        tx=tx,
        post={
            SYSTEM_ADDRESS: Account(nonce=0, balance=FUNDS),
            target: Account(storage={SLOT_EXECUTED: 0}),
        },
    )


@pytest.mark.pre_alloc_mutable
@pytest.mark.parametrize(
    "system_contract",
    ["beacon_roots", "history_storage"],
)
def test_system_address_sender_sets_system_contract_storage(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
    fork: Fork,
    system_contract: str,
) -> None:
    """
    Store a `SENDER` frame's word in a system contract, over the one the
    block's system call stored, when the system address sends the
    transaction through code that approves it.
    """
    sender = pre.deploy_contract(
        address=SYSTEM_ADDRESS, code=APPROVE_ALL, balance=FUNDS
    )

    storage: Dict[int, int | Hash]
    if system_contract == "beacon_roots":
        target = Address(Spec4788.BEACON_ROOTS_ADDRESS)
        timestamp_slot = BLOCK_TIMESTAMP % Spec4788.HISTORY_BUFFER_LENGTH
        written_slot = timestamp_slot + Spec4788.HISTORY_BUFFER_LENGTH
        storage = {timestamp_slot: BLOCK_TIMESTAMP, written_slot: FRAME_WORD}
    elif system_contract == "history_storage":
        target = Address(Spec2935.HISTORY_STORAGE_ADDRESS)
        written_slot = (BLOCK_NUMBER - 1) % Spec2935.HISTORY_SERVE_WINDOW
        storage = {written_slot: FRAME_WORD}
    else:
        raise ValueError(f"unknown system contract: {system_contract}")

    tx = Transaction(
        sender=sender,
        nonce=1,
        frames=[
            Frame.verify(code=APPROVE_ALL),
            Frame.sender(
                target=target,
                data=FRAME_WORD,
                gas_limit=SYSTEM_CONTRACT_FRAME_GAS,
                pin_gas=False,
            ),
        ],
    ).resolve_frames(fork)

    blockchain_test(
        pre=pre,
        blocks=[
            Block(
                txs=[tx],
                timestamp=BLOCK_TIMESTAMP,
                parent_beacon_block_root=HEADER_BEACON_ROOT,
                expected_block_access_list=BlockAccessListExpectation(
                    account_expectations={
                        sender: BalAccountExpectation(
                            nonce_changes=[
                                BalNonceChange(
                                    block_access_index=1, post_nonce=2
                                )
                            ],
                        ),
                        target: BalAccountExpectation(
                            storage_changes=[
                                BalStorageSlot(
                                    slot=written_slot,
                                    slot_changes=[
                                        BalStorageChange(
                                            block_access_index=1,
                                            post_value=FRAME_WORD,
                                        )
                                    ],
                                )
                            ],
                        ),
                    }
                ),
            )
        ],
        post={
            sender: Account(nonce=2),
            target: Account(storage=storage),
        },
    )


@pytest.mark.with_all_system_contract_request_types(
    selector=lambda cls: issubclass(cls, FeeSystemContractRequest)
)
@pytest.mark.parametrize(
    "from_system_address",
    [
        pytest.param(
            True, id="system_address", marks=pytest.mark.pre_alloc_mutable
        ),
        pytest.param(False, id="other_address"),
    ],
)
def test_system_address_sender_dequeues_requests(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
    fork: Fork,
    request_class: Type[FeeSystemContractRequest],
    from_system_address: bool,
) -> None:
    """
    Dequeue a request queued in the same block from a `SENDER` frame
    calling its predeploy as the system address, leaving the block
    without requests. A frame of any other sender leaves it queued.
    """
    sender = pre.deploy_contract(
        address=SYSTEM_ADDRESS if from_system_address else None,
        code=APPROVE_ALL,
        balance=FUNDS,
    )
    requester = pre.fund_eoa()
    request = request_class.from_index(1).with_source_address(requester)
    request.fee = request_class.get_fee(0)
    request_tx = Transaction(
        sender=requester,
        to=request.system_contract_address,
        value=request.value,
        data=request.calldata,
    )

    frame_tx = Transaction(
        sender=sender,
        nonce=1,
        frames=[
            Frame.verify(code=APPROVE_ALL),
            Frame.sender(
                target=request.system_contract_address,
                gas_limit=SYSTEM_CONTRACT_FRAME_GAS,
                pin_gas=False,
            ),
        ],
    ).resolve_frames(fork, pin_total_gas=False)

    included: List[FeeSystemContractRequest] = (
        [] if from_system_address else [request]
    )
    blockchain_test(
        pre=pre,
        blocks=[
            Block(
                txs=[request_tx, frame_tx],
                header_verify=Header(requests_hash=Requests(*included)),
            )
        ],
        post={
            requester: Account(nonce=1),
            sender: Account(nonce=2),
        },
    )


@pytest.mark.pre_alloc_mutable
def test_system_address_payer(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
) -> None:
    """
    Collect another sender's fee from the system address, whose code
    approves payment, and list its balance change in the block access
    list.
    """
    payer_code = Op.APPROVE(0, 0, Spec.APPROVE_PAYMENT)
    payer = pre.deploy_contract(
        address=SYSTEM_ADDRESS, code=payer_code, balance=FUNDS
    )
    sender = pre.fund_eoa()

    tx = Transaction(
        sender=sender,
        max_priority_fee_per_gas=0,
        frames=[
            Frame.proof(sender),
            Frame.verify(flags=Spec.APPROVE_EXECUTION),
            Frame.verify(
                flags=Spec.APPROVE_PAYMENT, target=payer, code=payer_code
            ),
        ],
    ).resolve_frames(fork, payer=payer)
    payer_post_balance = (
        FUNDS - tx.frame_settlement(fork).payer_gas_used() * BASE_FEE
    )

    state_test(
        env=Environment(base_fee_per_gas=BASE_FEE),
        pre=pre,
        tx=tx,
        post={
            sender: Account(nonce=1, balance_change=0),
            payer: Account(nonce=1, balance=payer_post_balance),
        },
        expected_block_access_list=BlockAccessListExpectation(
            account_expectations={
                payer: BalAccountExpectation(
                    nonce_changes=[],
                    balance_changes=[
                        BalBalanceChange(
                            block_access_index=1,
                            post_balance=payer_post_balance,
                        )
                    ],
                ),
            }
        ),
    )


@pytest.mark.parametrize(
    "value",
    [
        pytest.param(0, id="default_frame"),
        pytest.param(TRANSFER_VALUE, id="sender_frame_with_value"),
    ],
)
def test_system_address_frame_target(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    value: int,
) -> None:
    """
    Target the system address with a `DEFAULT` frame and with a `SENDER`
    frame transferring value, listing it in the block access list.
    """
    sender = pre.fund_eoa()
    pre.fund_address(SYSTEM_ADDRESS, amount=1)

    if value:
        frame = Frame.sender(
            target=SYSTEM_ADDRESS,
            value=value,
            logs=[transfer_log(sender, SYSTEM_ADDRESS, value)],
        )
        bal_expectation = BalAccountExpectation(
            balance_changes=[
                BalBalanceChange(block_access_index=1, post_balance=1 + value)
            ],
        )
    else:
        frame = Frame.default(target=SYSTEM_ADDRESS, logs=[])
        bal_expectation = BalAccountExpectation.empty()

    tx = Transaction(
        sender=sender,
        frames=[Frame.verify(logs=[]), frame],
    ).resolve_frames(fork)

    state_test(
        pre=pre,
        tx=tx,
        post={
            sender: Account(nonce=1),
            SYSTEM_ADDRESS: Account(balance=1 + value),
        },
        expected_block_access_list=BlockAccessListExpectation(
            account_expectations={SYSTEM_ADDRESS: bal_expectation}
        ),
    )
