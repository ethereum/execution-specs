"""Benchmark ether transfers to receivers that exist on-chain."""

import itertools
from functools import partial
from typing import Callable, Generator, Iterator

import pytest
from execution_testing import (
    Address,
    Alloc,
    BenchmarkTestFiller,
    Block,
    Bytecode,
    Fork,
    Frame,
    Op,
    ReceiptStatusExpected,
    RecipientType,
    Transaction,
    TransactionLog,
)

from tests.amsterdam.eip7708_eth_transfer_logs.spec import transfer_log
from tests.benchmark.helper.account_creator import (
    AccountCreator,
    AccountMode,
)
from tests.benchmark.helper.account_sender_receiver import (
    ContractSenderCode,
    contract_sender_address,
    register_bittrex_targets,
    register_contract_sender_targets,
    register_delegate_targets,
    yield_distinct_contract_receiver,
    yield_distinct_contract_sender,
    yield_distinct_create2_receiver,
    yield_distinct_delegate_receiver,
    yield_distinct_existent_receiver,
    yield_distinct_nonexistent_receiver,
    yield_distinct_sender,
)


@pytest.mark.repricing
@pytest.mark.parametrize(
    "case_id",
    [
        "diff_to_self",
        "diff_to_nonexistent",
        "diff_to_existent",
        "diff_to_contract",
        "diff_to_unique_code_jumpdest_contract",
        "diff_to_contract_minimal",
        "diff_to_contract_same_max",
        "diff_to_contract_diff_max",
        "diff_to_delegated_contract_diff",
    ],
)
@pytest.mark.parametrize("transfer_amount", [0, 1])
def test_ether_transfers_onchain_receivers(
    benchmark_test: BenchmarkTestFiller,
    pre: Alloc,
    case_id: str,
    transfer_amount: int,
    fork: Fork,
    gas_benchmark_value: int,
    verified_accounts: dict,
) -> None:
    """Benchmark ether transfers across different receiver account types."""
    senders = yield_distinct_sender()
    receiver_execution_gas = 0
    recipient_type = RecipientType.CONTRACT
    receivers: Generator[Address, None, None]

    register_targets: Callable[[int], None] | None = None
    match case_id:
        case "diff_to_self":
            receivers = senders
            recipient_type = RecipientType.SELF
        case "diff_to_nonexistent":
            receivers = yield_distinct_nonexistent_receiver()
            recipient_type = RecipientType.EMPTY_ACCOUNT
            creator = AccountCreator(AccountMode.NON_EXISTING_ACCOUNT)
            register_targets = partial(
                creator.register_targets,
                pre,
                verified_accounts=verified_accounts,
                label=case_id,
            )
        case "diff_to_existent":
            receivers = yield_distinct_existent_receiver()
            recipient_type = RecipientType.EOA
            creator = AccountCreator(AccountMode.EXISTING_EOA)
            register_targets = partial(
                creator.register_targets,
                pre,
                verified_accounts=verified_accounts,
                label=case_id,
            )
        case "diff_to_contract":
            receivers = yield_distinct_contract_receiver()
            # Runtime code is the same across all the receivers
            # Example contract: https://etherscan.io/address/0xa888df3ef62286dde06a79395760b9bce6c83c83#code
            executed_code = (
                Op.MSTORE(0x40, 0x60, new_memory_size=0x60)
                + Op.JUMPI(Op.PUSH2(0x49), Op.ISZERO(Op.CALLDATASIZE))
                + Op.JUMPDEST * 3
                + Op.JUMP(Op.PUSH2(0x50))
                + Op.JUMPDEST
            )
            receiver_execution_gas = executed_code.gas_cost(fork)
            # Bittrex CREATE contracts: address does not bind code, so only
            # presence (nonce>=1) is checked.
            register_targets = partial(
                register_bittrex_targets,
                pre,
                verified_accounts=verified_accounts,
            )
        case "diff_to_unique_code_jumpdest_contract":
            creator = AccountCreator(AccountMode.EXISTING_CONTRACT_JUMPDEST)
            receivers = yield_distinct_create2_receiver(creator.initcode)
            receiver_execution_gas = creator.execution_code.gas_cost(fork)
            register_targets = partial(
                creator.register_targets,
                pre,
                verified_accounts=verified_accounts,
                label=case_id,
            )
        case "diff_to_contract_minimal":
            creator = AccountCreator(AccountMode.EXISTING_CONTRACT_MINIMAL)
            receivers = yield_distinct_create2_receiver(creator.initcode)
            register_targets = partial(
                creator.register_targets,
                pre,
                verified_accounts=verified_accounts,
                label=case_id,
            )
        case "diff_to_contract_same_max":
            creator = AccountCreator(AccountMode.EXISTING_CONTRACT_SAME_MAX)
            receivers = yield_distinct_create2_receiver(creator.initcode)
            register_targets = partial(
                creator.register_targets,
                pre,
                verified_accounts=verified_accounts,
                label=case_id,
            )
        case "diff_to_contract_diff_max":
            creator = AccountCreator(AccountMode.EXISTING_CONTRACT_DIFF_MAX)
            receivers = yield_distinct_create2_receiver(creator.initcode)
            register_targets = partial(
                creator.register_targets,
                pre,
                verified_accounts=verified_accounts,
                label=case_id,
            )
        case "diff_to_delegated_contract_diff":
            receivers = yield_distinct_delegate_receiver()
            recipient_type = RecipientType.DELEGATION_7702
            register_targets = partial(
                register_delegate_targets,
                pre,
                verified_accounts=verified_accounts,
            )
        case _:
            raise ValueError(f"Unknown case: {case_id}")

    sends_value = transfer_amount > 0
    iteration_cost = (
        fork.transaction_intrinsic_cost_calculator()(
            sends_value=sends_value,
            recipient_type=recipient_type,
        )
        + fork.transaction_top_frame_execution_gas(
            sends_value=sends_value,
            recipient_type=recipient_type,
        )
        + fork.transaction_top_frame_state_gas(
            sends_value=sends_value,
            recipient_type=recipient_type,
        )
        + receiver_execution_gas
    )
    iteration_count = gas_benchmark_value // iteration_cost

    txs = []
    for _ in range(iteration_count):
        sender = next(senders)
        to = sender if case_id == "diff_to_self" else next(receivers)
        txs.append(
            Transaction(
                to=to,
                value=transfer_amount,
                gas_limit=iteration_cost,
                sender=sender,
            )
        )

    if register_targets is not None:
        register_targets(iteration_count)

    benchmark_test(
        pre=pre,
        post={},
        blocks=[Block(txs=txs)],
        expected_benchmark_gas_used=iteration_count * iteration_cost,
        verifications=[ReceiptStatusExpected()],
    )


@pytest.mark.repricing
@pytest.mark.valid_from("Bogota")
@pytest.mark.parametrize(
    "case_id,recipient_reused,frame_count,transfer_amount,sender_reused",
    [
        pytest.param(None, False, 1, 0, True, id="anchor-sender_reused"),
        pytest.param(None, False, 1, 0, False, id="anchor-sender_distinct"),
        *(
            pytest.param(
                case_id,
                recipient_reused,
                frame_count,
                transfer_amount,
                False,
                id=(
                    f"{case_id}-{'reused' if recipient_reused else 'distinct'}"
                    f"-{shape_id}"
                ),
            )
            # A self transfer follows the distinct senders, and a reused
            # nonexistent receiver would exist after the first transfer.
            for case_id, recipient_reused in [
                ("diff_to_self", False),
                ("diff_to_nonexistent", False),
                ("diff_to_existent", True),
                ("diff_to_existent", False),
                ("diff_to_contract_diff_max", True),
                ("diff_to_contract_diff_max", False),
                ("diff_to_contract_minimal", True),
                ("diff_to_contract_minimal", False),
                ("diff_to_delegated_contract_diff", True),
                ("diff_to_delegated_contract_diff", False),
            ]
            for frame_count, transfer_amount, shape_id in [
                (2, 0, "frames_2"),
                (32, 0, "frames_32"),
                (64, 0, "frames_64"),
                (64, 1, "frames_64-value"),
            ]
        ),
    ],
)
def test_frame_transaction_charges(
    benchmark_test: BenchmarkTestFiller,
    pre: Alloc,
    case_id: str | None,
    recipient_reused: bool,
    frame_count: int,
    transfer_amount: int,
    sender_reused: bool,
    fork: Fork,
    gas_benchmark_value: int,
    verified_accounts: dict,
) -> None:
    """
    Benchmark the charges per transaction, per frame and per value transfer.

    Each transaction comes from an existing contract sender, whose VERIFY
    frame approves execution and payment, followed by `frame_count - 1`
    SENDER frames that enter one receiver, each carrying `transfer_amount`.
    Regressing block runtime on the transaction, frame and value-bearing
    frame counts separates the three charges.
    """
    senders: Iterator[Address]
    nonces: Iterator[int]
    if sender_reused:
        # A contract sender deployed by CREATE2 starts at nonce 1.
        senders = itertools.repeat(contract_sender_address(0))
        nonces = itertools.count(1)
    else:
        senders = yield_distinct_contract_sender()
        nonces = itertools.repeat(1)

    # Neither the anchors nor a self transfer draw a receiver.
    receivers: Iterator[Address] = iter(())
    receiver_code = Bytecode()
    delegated = False
    account_creation_state_gas = 0
    creator: AccountCreator | None = None

    match case_id:
        case None:
            pass
        case "diff_to_self":
            receiver_code = ContractSenderCode.code_path(approve=False)
        case "diff_to_nonexistent":
            creator = AccountCreator(AccountMode.NON_EXISTING_ACCOUNT)
            receivers = yield_distinct_nonexistent_receiver()
            account_creation_state_gas = fork.transaction_top_frame_state_gas(
                sends_value=transfer_amount > 0,
                recipient_type=RecipientType.EMPTY_ACCOUNT,
            )
        case "diff_to_existent":
            creator = AccountCreator(AccountMode.EXISTING_EOA)
            receivers = yield_distinct_existent_receiver()
        case "diff_to_contract_minimal":
            creator = AccountCreator(AccountMode.EXISTING_CONTRACT_MINIMAL)
            receivers = yield_distinct_create2_receiver(creator.initcode)
            receiver_code = creator.execution_code
        case "diff_to_contract_diff_max":
            creator = AccountCreator(AccountMode.EXISTING_CONTRACT_DIFF_MAX)
            receivers = yield_distinct_create2_receiver(creator.initcode)
            receiver_code = creator.execution_code
        case "diff_to_delegated_contract_diff":
            # Each delegate is a distinct max-size contract that starts
            # with STOP.
            receivers = yield_distinct_delegate_receiver()
            receiver_code = Op.STOP
            delegated = True
        case _:
            raise ValueError(f"Unknown case: {case_id}")

    # Every SENDER frame draws its receiver. A nonexistent receiver is fresh
    # on every transfer; any other stays fixed within a transaction.
    if recipient_reused:
        receivers = itertools.repeat(next(receivers))
    elif case_id != "diff_to_nonexistent":
        receivers = (
            receiver for receiver in receivers for _ in range(frame_count - 1)
        )
    self_transfer = case_id == "diff_to_self"
    entered_receivers: set[Address] = set()

    def next_transaction() -> Transaction:
        """Build the next transaction of the block and resolve its frames."""
        sender = next(senders)
        frames = [
            Frame.verify(
                code=ContractSenderCode.code_path(approve=True),
                gas_limit_delta=0,
                state_gas_limit_delta=0,
                logs=[] if transfer_amount > 0 else None,
            )
        ]
        entered: set[Address] = set()
        for _ in range(1, frame_count):
            receiver = sender if self_transfer else next(receivers)
            # A receiver is cold, and created, only on its first entry.
            first_entry = receiver not in entered
            entered.add(receiver)
            logs: list[TransactionLog] | None
            if transfer_amount == 0:
                logs = None
            elif self_transfer:
                # A transfer to the sender itself emits no transfer log.
                logs = []
            else:
                logs = [transfer_log(sender, receiver, transfer_amount)]
            state_gas = account_creation_state_gas if first_entry else 0
            frames.append(
                Frame.sender(
                    target=receiver,
                    value=transfer_amount,
                    code=receiver_code,
                    warm=self_transfer or not first_entry,
                    delegated=delegated,
                    delegation_warm=delegated and not first_entry,
                    gas_limit_delta=0,
                    state_gas_limit=state_gas,
                    state_gas_used=state_gas,
                    logs=logs,
                )
            )
        entered_receivers.update(entered)
        return Transaction(
            sender=sender, nonce=next(nonces), frames=frames
        ).resolve_frames(fork)

    first_transaction = next_transaction()
    transaction_count = (
        gas_benchmark_value
        // first_transaction.frame_settlement(fork).block_header_gas_used()
    )
    txs = [first_transaction] + [
        next_transaction() for _ in range(transaction_count - 1)
    ]

    register_contract_sender_targets(
        pre,
        1 if sender_reused else transaction_count,
        verified_accounts=verified_accounts,
    )
    receiver_count = len(entered_receivers)
    if creator is not None:
        creator.register_targets(
            pre,
            receiver_count,
            verified_accounts=verified_accounts,
            label=case_id,
        )
    elif delegated:
        register_delegate_targets(
            pre, receiver_count, verified_accounts=verified_accounts
        )

    benchmark_test(
        pre=pre,
        post={},
        blocks=[Block(txs=txs)],
        expected_benchmark_gas_used=sum(
            tx.frame_settlement(fork).payer_gas_used() for tx in txs
        ),
        verifications=[ReceiptStatusExpected()],
    )
