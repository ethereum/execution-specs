"""
Test the `max_fee` budget of a frame transaction.

A single `max_fee` caps the transaction's total payment for its execution,
state, and blob gas. It must cover the worst case at the block's base fees,
`max_gas` at the base fee plus the blob gas at the blob base fee. The payer
escrows that worst case plus the largest tip the rest of the budget allows,
and at settlement the gas used is burned at the base fee while the coinbase
receives the tip per gas on the gas used, capped by what the escrow still
holds.
"""

from typing import List

import pytest
from execution_testing import (
    Account,
    Alloc,
    Bytes,
    Conditional,
    Environment,
    Fork,
    Frame,
    Hash,
    Op,
    StateTestFiller,
    Transaction,
    TransactionException,
    add_kzg_version,
)

from ...cancun.eip4844_blobs.spec import SpecHelpers as BlobSpecHelpers
from .helpers import (
    APPROVE_ALL,
    BASE_FEE,
    CURRENT_FRAME_INDEX,
    PRIORITY_FEE,
    as_sent,
    created_address,
    fee_budget,
    frame_data_create_code,
)
from .spec import Spec, ref_spec_8141

REFERENCE_SPEC_GIT_PATH = ref_spec_8141.git_path
REFERENCE_SPEC_VERSION = ref_spec_8141.version

pytestmark = pytest.mark.valid_from("Bogota")

FUNDS = 10**18
"""Sender balance before the transaction, which pays and escrows."""

PROBE_GAS = 100_000
"""Execution budget of a probe frame that stores what it reads."""

PROBE_STATE_GAS = 1_000_000
"""State budget of a probe frame, covering the slot it creates."""


def blob_versioned_hashes(count: int) -> List[Hash]:
    """Return `count` versioned hashes for the transaction to carry."""
    return add_kzg_version(list(range(1, count + 1)), 1)


@pytest.mark.parametrize(
    "budget_delta",
    [
        pytest.param(0, id="exact"),
        pytest.param(
            -1,
            id="one_below",
            marks=pytest.mark.exception_test,
        ),
    ],
)
@pytest.mark.parametrize(
    "blob_count",
    [
        pytest.param(0, id="no_blobs"),
        pytest.param(1, id="one_blob"),
    ],
)
def test_max_fee_boundary(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    blob_count: int,
    budget_delta: int,
) -> None:
    """
    Admit a transaction whose `max_fee` covers exactly its worst case,
    blob gas included, and reject one a wei short of it.
    """
    sender = pre.fund_eoa(amount=FUNDS)
    target = pre.deploy_contract(code=Op.STOP)
    frames = [
        Frame.verify(state_gas_limit=0),
        Frame.default(target=target),
    ]
    required_max_fee = fee_budget(
        fork, sender, frames, blob_count=blob_count
    ).required_max_fee

    tx = Transaction(
        sender=sender,
        max_fee=required_max_fee + budget_delta,
        blob_versioned_hashes=blob_versioned_hashes(blob_count),
        frames=frames,
        error=(
            TransactionException.INSUFFICIENT_MAX_FEE_PER_GAS
            if budget_delta < 0
            else None
        ),
    )

    state_test(
        env=Environment(base_fee_per_gas=BASE_FEE),
        pre=pre,
        tx=tx,
        post={sender: Account(nonce=0 if budget_delta < 0 else 1)},
    )


@pytest.mark.exception_test
@pytest.mark.parametrize(
    "budget_delta",
    [
        pytest.param(0, id="exact"),
        pytest.param(-1, id="one_below"),
    ],
)
def test_max_fee_checked_before_frames(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    budget_delta: int,
) -> None:
    """
    Test that a `max_fee` one wei below the base fee cost is rejected
    for its fee budget before any frame runs, although the only
    `VERIFY` frame would revert. At the exact budget the frame runs, and
    its revert invalidates the transaction instead.
    """
    # The sender can afford the transaction, so nothing but the fee
    # budget or the reverting frame refuses it.
    sender = pre.deploy_contract(code=Op.REVERT(0, 0), balance=FUNDS)
    frames = [Frame.verify()]
    if budget_delta == 0:
        error = TransactionException.TYPE_6_INVALID_FRAME_EXECUTION
    elif budget_delta == -1:
        error = TransactionException.INSUFFICIENT_MAX_FEE_PER_GAS
    else:
        raise ValueError(f"unknown budget_delta: {budget_delta!r}")

    tx = Transaction(
        sender=sender,
        nonce=1,
        frames=frames,
        max_fee=fee_budget(fork, sender, frames).required_max_fee
        + budget_delta,
        error=error,
    )

    state_test(
        env=Environment(base_fee_per_gas=BASE_FEE),
        pre=pre,
        tx=tx,
        post={sender: Account(nonce=1, balance_change=0)},
    )


@pytest.mark.parametrize(
    "budget",
    [
        pytest.param("full_tip", id="full_tip"),
        pytest.param("no_headroom", id="no_headroom"),
        pytest.param("partial_tip", id="partial_tip"),
        # A budget beyond the worst case plus the full tip is never
        # escrowed in full.
        pytest.param("surplus_budget", id="surplus_budget"),
    ],
)
def test_escrow(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    budget: str,
) -> None:
    """
    Escrow the worst case plus the largest tip the budget allows: the
    full tip on `max_gas` when the budget has room for it, and the whole
    budget when it does not, but never more than that worst case plus
    the full tip.
    """
    sender = pre.fund_eoa(amount=FUNDS)
    probe = pre.deploy_contract(
        code=Op.SSTORE(
            0, Op.SUB(FUNDS, Op.BALANCE(Op.TXPARAM(Spec.TXPARAM_SENDER)))
        )
        + Op.STOP
    )
    frames = [
        Frame.verify(state_gas_limit=0),
        Frame.default(
            target=probe,
            gas_limit=PROBE_GAS,
            state_gas_limit=PROBE_STATE_GAS,
        ),
    ]
    fees = fee_budget(fork, sender, frames)
    max_gas, required_max_fee = fees.max_gas, fees.required_max_fee
    full_tip = PRIORITY_FEE * max_gas
    max_fee = {
        "full_tip": required_max_fee + full_tip,
        "no_headroom": required_max_fee,
        "partial_tip": required_max_fee + full_tip // 2,
        "surplus_budget": required_max_fee + 2 * full_tip,
    }[budget]
    escrow = required_max_fee + min(full_tip, max_fee - required_max_fee)
    assert (escrow < max_fee) == (budget == "surplus_budget")

    tx = Transaction(
        sender=sender,
        max_fee=max_fee,
        max_priority_fee_per_gas=PRIORITY_FEE,
        frames=frames,
    )

    state_test(
        env=Environment(base_fee_per_gas=BASE_FEE),
        pre=pre,
        tx=tx,
        post={probe: Account(storage={0: escrow})},
    )


@pytest.mark.parametrize(
    "budget",
    [
        pytest.param("full_tip", id="full_tip"),
        pytest.param("no_headroom", id="no_headroom"),
        pytest.param("partial_tip", id="partial_tip"),
    ],
)
def test_tip_settlement(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    budget: str,
) -> None:
    """
    Pay the coinbase the tip per gas on the gas used, capped by what the
    escrow holds after the base fee on the gas used is burned, and refund
    the payer the rest.

    With no headroom in the budget, only the unused gas the escrow still
    covers at the base fee backs the tip.
    """
    unused_gas = 100
    sender = pre.fund_eoa(amount=FUNDS)
    # Execution well above the calldata floor, so the unused gas is not
    # absorbed by the floor.
    target_code = Op.JUMPDEST * 5_000 + Op.STOP
    target = pre.deploy_contract(code=target_code)
    target_gas = fork.frame_entry_gas_calculator()(
        target_warm=False
    ) + target_code.execution_cost(fork)
    verify_gas = fork.frame_entry_gas_calculator()(target_warm=True)
    frames = [
        Frame.verify(gas_limit=verify_gas, state_gas_limit=0),
        Frame.default(
            target=target,
            gas_limit=target_gas + unused_gas,
            state_gas_limit=0,
        ),
    ]
    fees = fee_budget(fork, sender, frames)
    max_gas, required_max_fee = fees.max_gas, fees.required_max_fee
    full_tip = PRIORITY_FEE * max_gas
    max_fee = {
        "full_tip": required_max_fee + full_tip,
        "no_headroom": required_max_fee,
        "partial_tip": required_max_fee + full_tip // 2,
    }[budget]
    escrow = required_max_fee + min(full_tip, max_fee - required_max_fee)

    sent_frames = as_sent(sender, frames)
    proof_gas = int(sent_frames[0].gas_limit)
    execution_gas = (
        fork.frame_transaction_intrinsic_cost_calculator()(
            frames=sent_frames,
            return_cost_deducted_prior_execution=True,
        )
        + proof_gas
        + verify_gas
        + target_gas
    )
    calldata_floor = fork.frame_transaction_data_floor_cost_calculator()(
        frames=sent_frames
    )
    assert execution_gas > calldata_floor
    gas_used = execution_gas
    assert gas_used == max_gas - unused_gas
    base_fee_paid = gas_used * BASE_FEE
    tip = min(PRIORITY_FEE * gas_used, escrow - base_fee_paid)
    # The premise of each case: only the full budget pays the whole tip.
    assert (tip == PRIORITY_FEE * gas_used) == (budget == "full_tip")

    tx = Transaction(
        sender=sender,
        max_fee=max_fee,
        max_priority_fee_per_gas=PRIORITY_FEE,
        frames=frames,
    )

    env = Environment(base_fee_per_gas=BASE_FEE)
    state_test(
        env=env,
        pre=pre,
        tx=tx,
        post={
            sender: Account(nonce=1, balance=FUNDS - base_fee_paid - tip),
            env.fee_recipient: Account(balance=tip),
        },
    )


@pytest.mark.parametrize(
    "budget",
    [
        pytest.param("full_tip", id="full_tip"),
        pytest.param("no_headroom", id="no_headroom"),
        pytest.param("one_wei_per_gas", id="one_wei_per_gas"),
        pytest.param("surplus_budget", id="surplus_budget"),
    ],
)
@pytest.mark.parametrize(
    "blob_count",
    [
        pytest.param(0, id="no_blobs"),
        pytest.param(1, id="one_blob"),
    ],
)
def test_gasprice(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    budget: str,
    blob_count: int,
) -> None:
    """
    Report through `GASPRICE` the base fee plus the tip per gas, capped
    by what the budget beyond the worst case pays for every unit of
    `max_gas`, leaving the blob fee out.
    """
    sender = pre.fund_eoa(amount=FUNDS)
    probe = pre.deploy_contract(code=Op.SSTORE(0, Op.GASPRICE) + Op.STOP)
    frames = [
        Frame.verify(state_gas_limit=0),
        Frame.default(
            target=probe,
            gas_limit=PROBE_GAS,
            state_gas_limit=PROBE_STATE_GAS,
        ),
    ]
    max_gas = fee_budget(fork, sender, frames).max_gas
    # A blob fee of at least a wei per unit of `max_gas`, so folding it
    # into `GASPRICE` would show.
    excess_blob_gas = (
        BlobSpecHelpers.get_min_excess_blob_gas_for_blob_gas_price(
            fork=fork,
            blob_gas_price=max_gas // fork.blob_gas_per_blob() + 1,
        )
        if blob_count
        else 0
    )
    required_max_fee = fee_budget(
        fork,
        sender,
        frames,
        blob_count=blob_count,
        excess_blob_gas=excess_blob_gas,
    ).required_max_fee
    assert required_max_fee - max_gas * BASE_FEE >= blob_count * max_gas
    max_fee, gas_price = {
        "full_tip": (
            required_max_fee + PRIORITY_FEE * max_gas,
            BASE_FEE + PRIORITY_FEE,
        ),
        "no_headroom": (required_max_fee, BASE_FEE),
        # One wei per gas of headroom, short of a gas's worth of the next.
        "one_wei_per_gas": (
            required_max_fee + 2 * max_gas - 1,
            BASE_FEE + 1,
        ),
        # A wei per gas beyond the full tip, which is never reported.
        "surplus_budget": (
            required_max_fee + (PRIORITY_FEE + 1) * max_gas,
            BASE_FEE + PRIORITY_FEE,
        ),
    }[budget]

    tx = Transaction(
        sender=sender,
        max_fee=max_fee,
        max_priority_fee_per_gas=PRIORITY_FEE,
        blob_versioned_hashes=blob_versioned_hashes(blob_count),
        frames=frames,
    )

    state_test(
        env=Environment(
            base_fee_per_gas=BASE_FEE, excess_blob_gas=excess_blob_gas
        ),
        pre=pre,
        tx=tx,
        post={probe: Account(storage={0: gas_price})},
    )


@pytest.mark.with_all_create_opcodes
def test_gasprice_is_the_same_in_every_frame(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    create_opcode: Op,
) -> None:
    """
    Test that `GASPRICE` returns `base_fee_per_gas + max_priority_fee //
    max_gas` in a `VERIFY`, a `SENDER` and a `DEFAULT` frame, in a call
    nested in a frame and in initcode a frame creates.
    """
    # The budget pays half the full tip, so `GASPRICE` is neither the
    # base fee nor the base fee plus `max_priority_fee_per_gas`.
    half_tip_per_gas = PRIORITY_FEE // 2
    gas_price = BASE_FEE + half_tip_per_gas
    record = Op.SSTORE(CURRENT_FRAME_INDEX, Op.GASPRICE) + Op.STOP
    recorder = pre.deploy_contract(code=record)
    caller = pre.deploy_contract(
        code=Op.POP(Op.CALL(gas=Op.GAS, address=recorder)) + Op.STOP
    )
    factory_code = frame_data_create_code(create_opcode, record)
    factory = pre.deploy_contract(code=factory_code)
    created = created_address(factory, create_opcode, record)
    # A `VERIFY` frame cannot write storage, so the sender approves only
    # if it reads the expected value.
    sender_code = Conditional(
        condition=Op.EQ(Op.GASPRICE, gas_price),
        if_true=APPROVE_ALL,
        if_false=Op.REVERT(0, 0),
    )
    sender = pre.deploy_contract(code=sender_code, balance=FUNDS)

    slot_gas = record.state_cost(fork)
    frame_gas = 200_000
    frames = [
        Frame.verify(pin_gas=False),
        Frame.sender(target=recorder, pin_gas=False, state_gas_used=slot_gas),
        Frame.default(target=recorder, pin_gas=False, state_gas_used=slot_gas),
        Frame.default(
            target=caller,
            gas_limit=frame_gas,
            pin_gas=False,
            state_gas_used=slot_gas,
        ),
        Frame.default(
            target=factory,
            data=Bytes(bytes(record)),
            gas_limit=frame_gas,
            pin_gas=False,
            # The creation's new account and the initcode's write.
            state_gas_used=factory_code.state_cost(fork) + slot_gas,
        ),
    ]
    fees = fee_budget(fork, sender, frames)
    max_gas, required_max_fee = fees.max_gas, fees.required_max_fee
    max_fee = required_max_fee + PRIORITY_FEE * max_gas // 2

    tx = Transaction(
        sender=sender,
        nonce=1,
        max_fee=max_fee,
        max_priority_fee_per_gas=PRIORITY_FEE,
        frames=frames,
    ).resolve_frames(fork)

    state_test(
        env=Environment(base_fee_per_gas=BASE_FEE),
        pre=pre,
        tx=tx,
        post={
            sender: Account(nonce_change=1),
            recorder: Account(
                storage={1: gas_price, 2: gas_price, 3: gas_price}
            ),
            created: Account(storage={4: gas_price}),
        },
    )
