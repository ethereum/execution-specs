"""
Tests for the BenchmarkTest class and its
transaction splitting functionality.
"""

import itertools
from collections.abc import Iterator
from typing import Any

import pytest

from execution_testing.base_types import Address, HexNumber
from execution_testing.benchmark import JumpLoopGenerator
from execution_testing.client_clis import TransitionTool
from execution_testing.fixtures import BlockchainFixture
from execution_testing.forks import Amsterdam, Bogota, Osaka
from execution_testing.specs.base import OpMode
from execution_testing.specs.benchmark import BenchmarkTest
from execution_testing.test_types import (
    EOA,
    Account,
    Alloc,
    Environment,
    Frame,
    FrameFlag,
    FrameOutcome,
    Transaction,
)
from execution_testing.tools import GasConsumer
from execution_testing.vm import Bytecode, Op


@pytest.mark.parametrize(
    "gas_benchmark_value_millions,expected_splits",
    [
        (1, 1),  # 1M / 16M = 1 transaction
        (10, 1),  # 10M / 16M = 1 transaction
        (30, 2),  # 30M / 16M = 2 transactions (16M + 14M)
        (45, 3),  # 45M / 16M = 3 transactions (16M + 16M + 13M)
        (60, 4),  # 60M / 16M = 4 transactions (16M + 16M + 16M + 12M)
        (100, 7),  # 100M / 16M = 7 transactions (6x16M + 4M)
        (150, 10),  # 150M / 16M = 10 transactions (9x16M + 6M)
    ],
)
def test_split_transaction(
    gas_benchmark_value_millions: int, expected_splits: int
) -> None:
    """
    Test that transaction splitting works
    correctly for Osaka fork gas cap.
    """
    gas_benchmark_value = gas_benchmark_value_millions * 1_000_000
    gas_limit_cap = 16_000_000  # Osaka's transaction gas limit cap

    # Create a minimal BenchmarkTest instance
    benchmark_test = BenchmarkTest(
        fork=Osaka,
        pre=Alloc(),
        post=Alloc(),
        tx=Transaction(sender=HexNumber(0), to=HexNumber(0), nonce=0),
        env=Environment(),
        gas_benchmark_value=gas_benchmark_value,
    )

    # Test the split_transaction method
    assert isinstance(benchmark_test.tx, Transaction)
    split_txs = benchmark_test.split_transaction(
        benchmark_test.tx, gas_limit_cap
    )

    # Verify the number of transactions
    assert len(split_txs) == expected_splits, (
        f"Expected {expected_splits} transactions for "
        f"{gas_benchmark_value_millions}M gas, got {len(split_txs)}"
    )

    total_gas = 0
    for i, tx in enumerate(split_txs):
        tx_gas_limit = tx.gas_limit
        assert tx_gas_limit is not None, f"Unexpected `None` gas_limit: {tx}"
        total_gas += tx_gas_limit
        # Verify no tx exceeds the cap
        assert tx_gas_limit <= gas_limit_cap, (
            f"Transaction {i} gas limit {tx_gas_limit} "
            f"exceeds cap {gas_limit_cap}"
        )
        # Verify gas distribution
        if i < len(split_txs) - 1:  # All but last should be at cap
            assert tx_gas_limit == gas_limit_cap, (
                f"Transaction {i} should have gas limit {gas_limit_cap}, "
                f"got {tx_gas_limit}"
            )
        else:
            # Last transaction should have the remainder
            if expected_splits > 1:
                expected_last_gas = gas_benchmark_value - (
                    gas_limit_cap * (expected_splits - 1)
                )
                assert tx_gas_limit == expected_last_gas, (
                    f"Last transaction should have {expected_last_gas} gas, "
                    f"got {tx_gas_limit}"
                )
        # Verify nonces increment correctly
        assert tx.nonce == i, f"Transaction {i} has incorrect nonce {tx.nonce}"
    # Verify total gas equals the benchmark value
    assert total_gas == gas_benchmark_value, (
        f"Total gas {total_gas} doesn't match benchmark "
        f"value {gas_benchmark_value}"
    )


@pytest.mark.parametrize(
    "gas_benchmark_value,gas_limit_cap",
    [
        (50_000_000, None),  # No cap - should return single transaction
        (50_000_000, 100_000_000),  # Cap higher than benchmark value
    ],
)
def test_split_transaction_edge_cases(
    gas_benchmark_value: int, gas_limit_cap: int | None
) -> None:
    """Test edge cases for transaction splitting."""
    fork = Osaka
    benchmark_test = BenchmarkTest(
        fork=fork,
        pre=Alloc(),
        post=Alloc(),
        tx=Transaction(
            sender=HexNumber(0),
            to=HexNumber(0),
            nonce=0,
            gas_limit=1_000_000_000,
        ),
        env=Environment(),
        gas_benchmark_value=gas_benchmark_value,
    )

    assert isinstance(benchmark_test.tx, Transaction)
    split_txs = benchmark_test.split_transaction(
        benchmark_test.tx, gas_limit_cap
    )

    # Should return single transaction in both cases
    assert len(split_txs) == 1, f"Expected 1 transaction, got {len(split_txs)}"

    if gas_limit_cap is None:
        # When no cap, gas_limit should be benchmark value
        assert split_txs[0].gas_limit == gas_benchmark_value
    else:
        # When cap > benchmark, gas_limit should be
        # min of tx.gas_limit and benchmark
        assert isinstance(benchmark_test.tx, Transaction)
        benchmark_test_tx_gas_limit = benchmark_test.tx.gas_limit
        assert benchmark_test_tx_gas_limit is not None, (
            "Transaction gas limit should not be None"
        )
        assert split_txs[0].gas_limit == min(
            benchmark_test_tx_gas_limit, gas_benchmark_value
        )


def alternating_blocks() -> Iterator[Bytecode]:
    """Yield blocks of three and four bytes."""
    for i in itertools.count():
        push = Op.PUSH1[i % 2**8] if i % 2 == 0 else Op.PUSH2[i % 2**16]
        yield push + Op.POP


def test_attack_block_iterable() -> None:
    """Take the attack blocks in order until the code is full."""
    setup = Op.PUSH0
    cleanup = Op.POP + Op.PUSH0 + Op.JUMPDEST * 3
    generator = JumpLoopGenerator(
        setup=setup, attack_block=alternating_blocks(), cleanup=cleanup
    )
    code = generator.generate_repeated_code(
        repeated_code=generator.attack_block,
        setup=setup,
        cleanup=cleanup,
        fork=Osaka,
    )

    # The code size limit leaves room for 3509 pairs of blocks plus one
    # three-byte block, which ends exactly at the limit.
    blocks = itertools.islice(alternating_blocks(), 7019)
    expected = (
        bytes(setup + Op.JUMPDEST)
        + b"".join(map(bytes, blocks))
        + bytes(cleanup + Op.JUMP(len(setup)))
    )
    assert len(expected) == Osaka.max_code_size()
    assert bytes(code) == expected


def test_attack_block_iterable_runs_out() -> None:
    """Stop at the end of a finite iterable of attack blocks."""
    generator = JumpLoopGenerator(attack_block=[Op.ADD, Op.MUL])
    code = generator.generate_repeated_code(
        repeated_code=generator.attack_block, fork=Amsterdam
    )
    assert bytes(code) == bytes(
        Op.JUMPDEST + Op.ADD + Op.MUL + Op.PUSH0 + Op.JUMP
    )


def test_attack_block_iterable_empty() -> None:
    """Reject an empty iterable of attack blocks."""
    generator = JumpLoopGenerator(attack_block=iter([]))
    with pytest.raises(AssertionError, match="no block"):
        generator.generate_repeated_code(
            repeated_code=generator.attack_block, fork=Osaka
        )


def test_attack_block_iterable_empty_block() -> None:
    """Reject an empty block among the attack blocks."""
    generator = JumpLoopGenerator(attack_block=iter([Bytecode()]))
    with pytest.raises(AssertionError, match="cannot be empty"):
        generator.generate_repeated_code(
            repeated_code=generator.attack_block, fork=Amsterdam
        )


FRAME_SENDER_KEY = 0x8141
"""Key of the `EOA` sending the frame transactions."""


def frame_transaction(
    sender: EOA,
    target: Address,
    code: Bytecode,
    outcome: FrameOutcome,
    **frame_fields: Any,
) -> Transaction:
    """Return a frame transaction running `code` at `target`."""
    return Transaction(
        sender=sender,
        frames=[
            Frame.verify(),
            Frame.sender(
                target=target,
                code=code,
                outcome=outcome,
                # An SSTORE needs more than the call stipend left.
                gas_limit_delta=Bogota.call_value_stipend(),
                state_gas_limit_delta=0,
                **frame_fields,
            ),
        ],
    )


@pytest.mark.parametrize("callable_tx", [False, True], ids=["tx", "callable"])
def test_repeat_frame_transaction_nonces(callable_tx: bool) -> None:
    """
    Number the copies of a frame transaction from its sender's first nonce,
    also when a callable builds each copy and draws a nonce from the sender.
    """
    sender = EOA(key=FRAME_SENDER_KEY)
    target = Address(0x1234)

    def transaction() -> Transaction:
        return frame_transaction(
            sender, target, Bytecode(), FrameOutcome.SUCCESS
        )

    benchmark_test = BenchmarkTest(
        fork=Bogota,
        pre=Alloc(),
        tx=transaction if callable_tx else transaction(),
        gas_benchmark_value=1_000_000,
    )
    assert benchmark_test.blocks is not None
    txs = benchmark_test.blocks[-1].txs
    assert len(txs) > 2
    assert [tx.nonce for tx in txs] == list(range(len(txs)))


def test_repeat_frame_transaction_nonces_per_sender() -> None:
    """
    Number each sender's copies on their own when a callable alternates
    between senders that start at different nonces.
    """
    first_nonces = {
        EOA(key=FRAME_SENDER_KEY): 0,
        EOA(key=FRAME_SENDER_KEY + 1): 5,
    }
    senders = itertools.cycle(first_nonces)

    def transaction() -> Transaction:
        sender = next(senders)
        return Transaction(
            sender=sender,
            nonce=first_nonces[sender],
            frames=[Frame.verify(), Frame.sender(target=Address(0x1234))],
        )

    benchmark_test = BenchmarkTest(
        fork=Bogota,
        pre=Alloc(),
        tx=transaction,
        gas_benchmark_value=1_000_000,
    )
    assert benchmark_test.blocks is not None
    txs = benchmark_test.blocks[-1].txs
    assert len(txs) > 4
    for sender, first in first_nonces.items():
        nonces = [tx.nonce for tx in txs if tx.sender == sender]
        assert nonces == list(range(first, first + len(nonces)))


def test_repeat_frame_transaction_payer_per_copy() -> None:
    """
    Name in each copy's receipt the payer a callable returns for that
    copy, when every copy has a payer of its own.
    """
    sender = EOA(key=FRAME_SENDER_KEY)
    payers = (Address(0x1000 + index) for index in itertools.count())

    def transaction() -> Transaction:
        return Transaction(
            sender=sender,
            frames=[
                Frame.verify(flags=FrameFlag.APPROVE_EXECUTION),
                Frame.verify(
                    flags=FrameFlag.APPROVE_PAYMENT, target=next(payers)
                ),
            ],
        )

    def payer_of(tx: Transaction) -> Address:
        assert tx.frames is not None
        (target,) = (
            frame.target
            for frame in tx.frames
            if frame.flags == FrameFlag.APPROVE_PAYMENT
        )
        assert target is not None
        return Address(target)

    benchmark_test = BenchmarkTest(
        fork=Bogota,
        pre=Alloc(),
        tx=transaction,
        payer=payer_of,
        gas_benchmark_value=1_000_000,
    )
    assert benchmark_test.blocks is not None
    txs = benchmark_test.blocks[-1].txs
    assert len(txs) > 2
    named = []
    for tx in txs:
        assert tx.expected_receipt is not None
        named.append(tx.expected_receipt.payer)
    assert named == [payer_of(tx) for tx in txs]
    assert len(set(named)) == len(txs)


@pytest.mark.parametrize(
    "outcome", [FrameOutcome.SUCCESS, FrameOutcome.REVERT], ids=str
)
def test_repeat_frame_transaction_refund(
    default_t8n: TransitionTool, outcome: FrameOutcome
) -> None:
    """
    Expect the gas the copies of a frame transaction are charged, after the
    execution refund a frame setting a slot and clearing it again earns.
    """
    fork = Bogota
    sender = EOA(key=FRAME_SENDER_KEY)
    target = Address(0x1234)
    # Burn enough gas first that the refund stays under its cap.
    code: Bytecode = GasConsumer(gas=100_000, fork=fork)
    code += Op.SSTORE(0, 1, key_warm=False, original_value=0, new_value=1)
    code += Op.SSTORE(
        0, 0, key_warm=True, original_value=0, current_value=1, new_value=0
    )
    if outcome == FrameOutcome.SUCCESS:
        code += Op.STOP
    elif outcome == FrameOutcome.REVERT:
        code += Op.REVERT(0, 0)
    else:
        raise ValueError(outcome)
    # Clearing the slot again refills the state gas setting it drew.
    tx = frame_transaction(sender, target, code, outcome, state_gas_used=0)

    settlement = (
        frame_transaction(
            sender, target, code, FrameOutcome.SUCCESS, state_gas_used=0
        )
        .resolve_frames(fork)
        .frame_settlement(fork)
    )
    cap = settlement.gas_before_refund // fork.max_refund_quotient()
    assert 0 < settlement.effective_refund < cap

    benchmark_test = BenchmarkTest(
        fork=fork,
        pre=Alloc(
            {
                sender: Account(balance=10**21),
                target: Account(code=code),
            }
        ).with_genesis_accounts(),
        tx=tx,
        gas_benchmark_value=1_000_000,
        operation_mode=OpMode.BENCHMARKING,
    )
    assert benchmark_test.blocks is not None
    assert len(benchmark_test.blocks[-1].txs) > 1
    fill_result = benchmark_test.generate(
        t8n=default_t8n, fixture_format=BlockchainFixture
    )
    benchmark_test.validate_benchmark_gas(
        benchmark_gas_used=fill_result.benchmark_gas_used,
        benchmark_block_gas_used=fill_result.benchmark_block_gas_used,
        gas_benchmark_value=benchmark_test.gas_benchmark_value,
    )
