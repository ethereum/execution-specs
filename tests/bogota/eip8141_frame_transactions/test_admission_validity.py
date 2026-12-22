"""
Admission validity tests for
[EIP-8141: Frame Transaction](https://eips.ethereum.org/EIPS/eip-8141).

The rules here need context beyond the transaction itself — the block
environment or the sender's account state — so their verdicts are
pinned only by state tests: a client cannot generally evaluate them on
the transaction alone and may accept such a transaction at that level.
Rules decidable from the transaction alone are in
`test_static_validity.py`, where every case is also pinned at the
transaction level.
"""

from typing import Any, Dict, List, Optional

import pytest
from execution_testing import (
    Account,
    Alloc,
    Block,
    BlockchainTestFiller,
    BlockException,
    Environment,
    Fork,
    Frame,
    Op,
    StateTestFiller,
    Transaction,
    TransactionException,
)

from .spec import Spec, ref_spec_8141

REFERENCE_SPEC_GIT_PATH = ref_spec_8141.git_path
REFERENCE_SPEC_VERSION = ref_spec_8141.version

pytestmark = pytest.mark.valid_from("Bogota")


ADMISSION_CASES = [
    pytest.param(
        # No budget covers a worst case of zero, since every frame
        # transaction pays a nonzero intrinsic cost at the base fee.
        dict(max_fee=0),
        TransactionException.INSUFFICIENT_MAX_FEE_PER_GAS,
        id="max_fee_zero",
        marks=pytest.mark.exception_test,
    ),
    pytest.param(
        # The escrow is the worst case plus the largest tip, never the
        # budget itself, so the largest budget is includable.
        dict(max_fee=2**128 - 1),
        None,
        id="max_fee_at_max",
    ),
]
"""
Field-level variations of a minimal frame transaction, each with the
exception a rule evaluated at admission must reject it with, or `None`
where the variation stays exactly within the rule's bound.
"""


@pytest.mark.parametrize("tx_overrides,error", ADMISSION_CASES)
def test_admission_constraints(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    tx_overrides: Dict[str, Any],
    error: Optional[TransactionException],
) -> None:
    """
    Vary one transaction-level field of a minimal frame transaction and
    check that a rule evaluated at admission rejects it, or accepts it
    exactly within the rule's bound.

    Override values that depend on the fork are expressed as callables
    taking the fork, since the parametrize table is built before the
    fork is known.
    """
    # The sender holds the largest representable balance so that even
    # the case priced at the largest includable fee cap can escrow its
    # maximum cost when a frame approves payment.
    sender = pre.fund_eoa(amount=2**256 - 1)
    tx_kwargs: Dict[str, Any] = dict(
        sender=sender,
        frames=[Frame.verify()],
        error=error,
    )
    tx_kwargs.update(
        {
            key: value(fork) if callable(value) else value
            for key, value in tx_overrides.items()
        }
    )
    tx = Transaction(**tx_kwargs)

    state_test(
        pre=pre,
        tx=tx,
        # The sender's nonce only increments if the transaction is
        # valid and executes.
        post={sender: Account(nonce=0 if error else 1)},
    )


# Funding an EOA with a custom nonce mutates the shared pre-alloc.
@pytest.mark.pre_alloc_mutable
def test_nonce_at_maximum(
    state_test: StateTestFiller,
    pre: Alloc,
) -> None:
    """
    Accept a frame transaction whose nonce is one below the overflow
    bound: the highest nonce a frame transaction may carry, leaving
    room for the post-execution increment.
    """
    sender = pre.fund_eoa(nonce=2**64 - 2)
    tx = Transaction(
        sender=sender,
        nonce=2**64 - 2,
        frames=[Frame.verify()],
    )

    state_test(
        pre=pre,
        tx=tx,
        post={sender: Account(nonce=2**64 - 1)},
    )


BLOCK_GAS_LIMIT = 200_000
"""
Block gas limit sized so a single frame transaction's reservation can
cross it in either dimension.
"""

CAPACITY_EXECUTION_GAS = 50_000
"""Execution budget of the state- and floor-dimension capacity cases."""

CAPACITY_FLOOR_DATA_LENGTH = 3_000
"""Frame data whose calldata floor outweighs `CAPACITY_EXECUTION_GAS`."""


@pytest.mark.parametrize(
    "dimension,excess",
    [
        pytest.param("execution", 0, id="execution_reservation_at_limit"),
        pytest.param(
            "execution",
            1,
            id="execution_reservation_above_limit",
            marks=pytest.mark.exception_test,
        ),
        pytest.param("state", 0, id="state_reservation_at_limit"),
        pytest.param(
            "state",
            1,
            id="state_reservation_above_limit",
            marks=pytest.mark.exception_test,
        ),
        pytest.param("floor", 0, id="floor_reservation_at_limit"),
        pytest.param(
            "floor",
            1,
            id="floor_reservation_above_limit",
            marks=pytest.mark.exception_test,
        ),
    ],
)
def test_block_capacity_reservations(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
    fork: Fork,
    dimension: str,
    excess: int,
) -> None:
    """
    Reserve a block's remaining capacity per gas dimension.

    A frame transaction reserves the intrinsic cost plus the frames'
    execution budgets in the execution dimension, or the calldata floor
    where it is larger, and both of the frames' budgets in the state
    dimension, since state charges can spill into execution gas. A
    reservation at the block's gas limit is includable; one unit above
    leaves the transaction unincludable and the block invalid.
    """
    sender = pre.deploy_contract(
        code=Op.APPROVE(0, 0, Spec.APPROVE_EXECUTION_AND_PAYMENT),
        balance=10**18,
    )
    # A contract sender carries no proof frames and the frame no data,
    # so a frame count prices the intrinsic cost exactly.
    intrinsic = fork.frame_transaction_intrinsic_cost_calculator()(
        frames=1,
        return_cost_deducted_prior_execution=True,
    )
    block_gas_limit = BLOCK_GAS_LIMIT
    frames: List[Frame]
    if dimension == "execution":
        frames = [
            Frame.verify(
                gas_limit=BLOCK_GAS_LIMIT - intrinsic + excess,
                state_gas_limit=0,
            )
        ]
    elif dimension == "state":
        frames = [
            Frame.verify(
                gas_limit=CAPACITY_EXECUTION_GAS,
                state_gas_limit=(
                    BLOCK_GAS_LIMIT - CAPACITY_EXECUTION_GAS + excess
                ),
            )
        ]
    elif dimension == "floor":
        frames = [
            Frame.verify(gas_limit=CAPACITY_EXECUTION_GAS, state_gas_limit=0),
            Frame.default(
                gas_limit=0,
                state_gas_limit=0,
                data=bytes(CAPACITY_FLOOR_DATA_LENGTH),
            ),
        ]
        # The floor moves in whole bytes, so the block limit is set to it.
        block_gas_limit = (
            fork.frame_transaction_data_floor_cost_calculator()(frames=frames)
            - excess
        )
        # The premise of the case: only the floor reaches the limit.
        standard = fork.frame_transaction_intrinsic_cost_calculator()(
            frames=frames, return_cost_deducted_prior_execution=True
        ) + sum(int(frame.gas_limit) for frame in frames)
        assert standard < block_gas_limit
    else:
        raise ValueError(f"unknown dimension: {dimension}")

    tx = Transaction(
        sender=sender,
        nonce=1,
        frames=frames,
        error=(
            TransactionException.GAS_ALLOWANCE_EXCEEDED if excess else None
        ),
    )

    blockchain_test(
        pre=pre,
        blocks=[
            Block(
                txs=[tx],
                gas_limit=block_gas_limit,
                exception=(
                    [
                        BlockException.GAS_USED_OVERFLOW,
                        TransactionException.GAS_ALLOWANCE_EXCEEDED,
                    ]
                    if excess
                    else None
                ),
            )
        ],
        post={sender: Account(nonce=1 if excess else 2)},
        genesis_environment=Environment(gas_limit=block_gas_limit),
    )
