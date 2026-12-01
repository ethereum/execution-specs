"""Transaction and block packing helpers for benchmark gas budgets."""

from collections.abc import Callable, Sequence

from execution_testing import (
    AccessList,
    Address,
    Alloc,
    Block,
    Fork,
    Hash,
    Transaction,
    TransactionWithCost,
)

from tests.bogota.eip8141_frame_transactions.helpers import FrameTransaction

from .enums import CacheStrategy


def build_benchmark_txs(
    *,
    pre: Alloc,
    fork: Fork,
    gas_benchmark_value: int,
    tx_gas_limit: int,
    attack_contract_address: Address,
    setup_cost: int,
    iteration_cost: int,
    calldata_builder: Callable[[int, int], bytes] | None = None,
    access_list: list[AccessList] | None = None,
) -> tuple[list[Transaction], int]:
    """
    Build benchmark transactions filling gas_benchmark_value.

    Partition the total gas budget into transactions, each
    containing as many loop iterations as the per-tx gas limit
    allows.  Return (txs, total_gas_consumed).

    The default calldata layout is ``Hash(num_iters) +
    Hash(counter_offset)``.  Pass *calldata_builder* to override.
    """
    intrinsic_cost_calc = fork.transaction_intrinsic_cost_calculator()
    max_intrinsic = intrinsic_cost_calc(
        access_list=access_list or [],
        calldata=b"\xff" * 64,
    )

    gas_remaining = gas_benchmark_value
    txs: list[Transaction] = []
    counter_offset = 0
    total_gas_consumed = 0

    while gas_remaining > (max_intrinsic + setup_cost + iteration_cost):
        gas_available = min(gas_remaining, tx_gas_limit)

        if gas_available < max_intrinsic + setup_cost:
            break

        num_iters = (
            gas_available - max_intrinsic - setup_cost
        ) // iteration_cost

        if num_iters == 0:
            break

        if calldata_builder is not None:
            calldata = calldata_builder(num_iters, counter_offset)
        else:
            calldata = bytes(Hash(num_iters) + Hash(counter_offset))
        actual_intrinsic = intrinsic_cost_calc(
            access_list=access_list or [],
            calldata=calldata,
            return_cost_deducted_prior_execution=True,
        )
        tx_gas = actual_intrinsic + setup_cost + num_iters * iteration_cost

        txs.append(
            Transaction(
                gas_limit=tx_gas,
                data=calldata,
                to=attack_contract_address,
                sender=pre.fund_eoa(),
                access_list=access_list or [],
            )
        )

        total_gas_consumed += tx_gas
        gas_remaining -= gas_available
        counter_offset += num_iters

    assert txs, "Gas loop produced zero transactions"
    return txs, total_gas_consumed


def build_cache_strategy_blocks(
    cache_strategy: CacheStrategy,
    txs: Sequence[Transaction],
    cache_txs: Sequence[Transaction],
) -> list[Block]:
    """
    Assemble benchmark blocks based on cache strategy.

    For CACHE_PREVIOUS_BLOCK, prepend a warmup block before the
    execution block so that client caches are hot but EVM state is
    cold.  Otherwise return a single execution block.
    """
    if cache_strategy != CacheStrategy.CACHE_PREVIOUS_BLOCK:
        return [Block(txs=txs)]
    return [Block(txs=cache_txs), Block(txs=txs)]


def pack_transactions_into_blocks(
    transactions: list[Transaction],
    block_gas_budget: int,
) -> list[Block]:
    """
    Pack transactions into blocks without exceeding block_gas_budget.

    A block's gas occupancy is the maximum across the independent
    EIP-8037 gas dimensions rather than their sum, so the execution and
    state dimensions are accumulated separately.
    """
    blocks: list[Block] = []
    current_txs: list[Transaction] = []
    execution_gas = 0
    state_gas = 0

    for tx in transactions:
        if isinstance(tx, TransactionWithCost):
            tx_execution, tx_state = tx.execution_cost, tx.state_cost
        else:
            tx_execution, tx_state = int(tx.gas_limit), 0
        occupancy = max(execution_gas + tx_execution, state_gas + tx_state)
        if occupancy > block_gas_budget and current_txs:
            blocks.append(Block(txs=current_txs))
            current_txs = []
            execution_gas = 0
            state_gas = 0

        current_txs.append(tx)
        execution_gas += tx_execution
        state_gas += tx_state

    if current_txs:
        blocks.append(Block(txs=current_txs))

    return blocks


def attack_frame_transactions(
    fork: Fork,
    gas_benchmark_value: int,
    build_transaction: Callable[[int, int], FrameTransaction],
) -> list[FrameTransaction]:
    """
    Return the frame transactions that together spend
    `gas_benchmark_value`.

    `build_transaction(nonce, attack_gas)` returns a transaction whose
    attack frame forfeits its `attack_gas` budget and whose other frames
    are budgeted exactly what they spend, so the execution gas cap of a
    transaction bounds the attack budget it can carry.
    """
    gas_limit_cap = fork.transaction_gas_limit_cap()
    assert gas_limit_cap is not None
    probe = build_transaction(0, 0)
    overhead = probe.payer_gas_used()
    attack_gas_cap = gas_limit_cap - probe.execution_gas

    transactions: list[FrameTransaction] = []
    remaining = gas_benchmark_value
    while remaining > overhead:
        attack_gas = min(attack_gas_cap, remaining - overhead)
        transaction = build_transaction(len(transactions), attack_gas)
        transactions.append(transaction)
        remaining -= transaction.payer_gas_used()
    return transactions
