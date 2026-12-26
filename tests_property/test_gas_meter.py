"""
Properties of the [EIP-8037] two-pool gas meter, in one frame and across a
call into a child frame.

State gas draws from a reservoir before spilling into `gas_left`, and
refunds credit the pools in reverse order.

[EIP-8037]: https://eips.ethereum.org/EIPS/eip-8037
"""

import inspect
from types import ModuleType
from typing import Callable, List

import pytest
from ethereum_types.numeric import Uint
from hypothesis import example, given
from hypothesis import strategies as st
from hypothesis.stateful import (
    RuleBasedStateMachine,
    initialize,
    invariant,
    rule,
)

from ethereum_spec_tools.forks import Hardfork

from .forks import targets
from .gas_meter import (
    CHARGES,
    CHARGES_AND_REFUNDS,
    NO_EFFECTS,
    Effects,
    FrameSetup,
    MeterFields,
    MeterOp,
    apply_ops,
    effects,
    frame_setups,
    fresh_frame,
    meter_fields,
    op_lists,
    set_up_frame,
)
from .strategies import (
    AMOUNT_BOUND,
    RETAINED_FRACTION,
    aim_at,
    amounts,
    pools,
)


@targets(
    "vm.gas.commit_state_gas",
    "vm.gas.restore_state_gas",
    "vm.gas.forfeit_remaining_gas",
)
@given(
    gas_left=pools(),
    reservoir=pools(),
    pre_charges=op_lists(CHARGES, max_size=6),
    commit=st.booleans(),
    post_ops=op_lists(CHARGES_AND_REFUNDS),
    refund_counter=st.integers(min_value=-(1 << 20), max_value=1 << 20),
    halt=st.booleans(),
)
# A commit that folds a spill in, then more spill: the rollback returns
# only the spill made since the commit.
@example(
    gas_left=1000,
    reservoir=10,
    pre_charges=[("state", 30)],
    commit=True,
    post_ops=[("state", 5)],
    refund_counter=3,
    halt=False,
)
# A refund after such a commit goes to the reservoir, not to `gas_left`.
@example(
    gas_left=1000,
    reservoir=10,
    pre_charges=[("state", 30)],
    commit=True,
    post_ops=[("refund", 7), ("state", 5)],
    refund_counter=0,
    halt=True,
)
def test_restore_returns_to_the_last_commit(
    gas: ModuleType,
    gas_left: int,
    reservoir: int,
    pre_charges: List[MeterOp],
    commit: bool,
    post_ops: List[MeterOp],
    refund_counter: int,
    halt: bool,
) -> None:
    """
    A frame rollback undoes every state charge and refund since the last
    commit, keeps the regular gas spent since then, and leaves the state
    gas charged before the commit in place. A halt then burns `gas_left`.
    """
    frame = fresh_frame(gas, gas_left, reservoir)
    meter = frame.gas_meter
    if commit:
        _, committed, _ = apply_ops(gas, frame, pre_charges)
        # A commit right as the reservoir runs dry splits the spill.
        aim_at(committed, reservoir, "committed state gas near the reservoir")
        gas.commit_state_gas(meter)
        ops_after_commit = post_ops
    else:
        # Without a commit the rollback point is the frame entry.
        committed = 0
        ops_after_commit = pre_charges + post_ops
    at_commit = meter_fields(meter)
    regular_after_commit, _, _ = apply_ops(gas, frame, ops_after_commit)
    meter.refund_counter = refund_counter

    gas.restore_state_gas(meter)
    if halt:
        gas.forfeit_remaining_gas(meter)

    expected_gas_left = (
        0 if halt else at_commit.gas_left - regular_after_commit
    )
    assert meter_fields(meter) == at_commit._replace(
        gas_left=expected_gas_left
    )
    assert gas.tx_state_gas_used(meter, Uint(reservoir)) == committed


@targets("vm.gas.restore_state_gas_to_entry", "vm.gas.commit_state_gas")
@given(
    gas_left=pools(),
    reservoir=pools(),
    first_charges=op_lists(CHARGES, max_size=6),
    commit=st.booleans(),
    second_charges=op_lists(CHARGES, max_size=6),
)
def test_restore_to_entry_undoes_the_commit(
    gas: ModuleType,
    gas_left: int,
    reservoir: int,
    first_charges: List[MeterOp],
    commit: bool,
    second_charges: List[MeterOp],
) -> None:
    """
    A failure before dispatch refills every state charge, committed or
    not, so only the regular charges stay paid.
    """
    frame = fresh_frame(gas, gas_left, reservoir)
    meter = frame.gas_meter
    regular_first, _, _ = apply_ops(gas, frame, first_charges)
    if commit:
        gas.commit_state_gas(meter)
    regular_second, _, _ = apply_ops(gas, frame, second_charges)

    gas.restore_state_gas_to_entry(meter, Uint(reservoir))

    assert meter_fields(meter) == meter_fields(
        fresh_frame(
            gas, gas_left - regular_first - regular_second, reservoir
        ).gas_meter
    )
    assert gas.tx_state_gas_used(meter, Uint(reservoir)) == 0


@targets(
    "vm.gas.restore_child_gas",
    "vm.gas.withhold_create_gas",
    "vm.gas.drain_state_gas_reservoir",
)
@given(
    gas_left=pools(),
    reservoir=pools(),
    prefix=op_lists(CHARGES_AND_REFUNDS),
)
def test_restore_child_gas_undoes_withhold_and_drain(
    gas: ModuleType,
    gas_left: int,
    reservoir: int,
    prefix: List[MeterOp],
) -> None:
    """
    A creation hands its child all but a 64th of the parent's gas and the
    whole reservoir, and a child that is never entered hands back what it
    was given, which restores the parent exactly. From frame transactions
    on the reservoir is handed down only once the child is entered.
    """
    frame = fresh_frame(gas, gas_left, reservoir)
    apply_ops(gas, frame, prefix)
    meter = frame.gas_meter
    before = meter_fields(meter)
    restore = gas.restore_child_gas
    hands_back_state_gas = (
        "state_gas_reservoir" in inspect.signature(restore).parameters
    )

    child_gas = gas.withhold_create_gas(meter)
    assert child_gas == before.gas_left - before.gas_left // RETAINED_FRACTION
    if hands_back_state_gas:
        child_reservoir = gas.drain_state_gas_reservoir(meter)
        restore(meter, child_gas, child_reservoir)
        assert meter_fields(meter) == before
    else:
        restore(meter, child_gas)
        assert meter_fields(meter) == before
        child_reservoir = gas.drain_state_gas_reservoir(meter)
        assert meter_fields(meter) == before._replace(state_gas_left=0)
    assert child_reservoir == before.state_gas_left


@targets("vm.gas.charge_state_gas", "vm.gas.credit_state_gas_refund")
@given(setup=frame_setups(), amount=amounts())
# A charge that empties the reservoir and spills, in a frame that has
# already spilled and committed: the refund must split the same way.
@example(
    setup=FrameSetup(100, 10, [("state", 30)], True, [("state", 5)]),
    amount=25,
)
@example(setup=FrameSetup(100, 10, [], False, []), amount=25)
def test_refund_undoes_a_state_charge(
    gas: ModuleType, setup: FrameSetup, amount: int
) -> None:
    """
    Refunding a state charge right after it returns every part of it to
    the pool it came from, so the meter is exactly as it was.
    """
    frame = set_up_frame(gas, setup)
    meter = frame.gas_meter
    before = meter_fields(meter)
    amount = min(amount, before.gas_left + before.state_gas_left)
    aim_at(amount, before.state_gas_left, "charge near the reservoir")

    gas.charge_state_gas(frame, Uint(amount))
    gas.credit_state_gas_refund(meter, Uint(amount))

    assert meter_fields(meter) == before


@targets(
    "vm.incorporate_child",
    "vm.gas.commit_state_gas",
    "vm.gas.drain_state_gas_reservoir",
    "vm.gas.restore_state_gas",
    "vm.gas.forfeit_remaining_gas",
)
@given(
    setup=frame_setups(),
    parent_effects=effects(),
    grant=pools(),
    # A merge repays the parent's spill from what the child refunded.
    child_ops=op_lists(CHARGES_AND_REFUNDS + ("refund",)),
    parent_refund_counter=st.integers(min_value=-(1 << 20), max_value=1 << 20),
    child_refund_counter=st.integers(min_value=-(1 << 20), max_value=1 << 20),
    child_effects=effects(),
    # A merge has the most to get wrong, so success is drawn most often.
    outcome=st.sampled_from(["success", "success", "revert", "halt"]),
)
# The child's refund is smaller than the parent's spill, so the reservoir
# and not the spill bounds what the merge repays. Both frames hold logs,
# which keep their order.
@example(
    setup=FrameSetup(1000, 0, [], False, [("spill", 100)]),
    parent_effects=Effects((6,), {7}, {8}, {(9, 0)}),
    grant=500,
    child_ops=[("refund", 40)],
    parent_refund_counter=3,
    child_refund_counter=5,
    child_effects=Effects((1,), {2}, {3}, {(4, 5)}),
    outcome="success",
)
# The parent committed its spill, which a merge must not repay.
@example(
    setup=FrameSetup(1000, 0, [("spill", 50)], True, []),
    parent_effects=NO_EFFECTS,
    grant=100,
    child_ops=[("refund", 30)],
    parent_refund_counter=0,
    child_refund_counter=0,
    child_effects=NO_EFFECTS,
    outcome="success",
)
# The child spills past the reservoir it was lent, and its parent takes
# the spill on.
@example(
    setup=FrameSetup(1000, 50, [], False, []),
    parent_effects=NO_EFFECTS,
    grant=500,
    child_ops=[("spill", 100)],
    parent_refund_counter=0,
    child_refund_counter=0,
    child_effects=NO_EFFECTS,
    outcome="success",
)
def test_child_gas_returns_exactly(
    spec: Hardfork,
    gas: ModuleType,
    setup: FrameSetup,
    parent_effects: Effects,
    grant: int,
    child_ops: List[MeterOp],
    parent_refund_counter: int,
    child_refund_counter: int,
    child_effects: Effects,
    outcome: str,
) -> None:
    """
    A successful child leaves its parent's meter as if the parent had run
    the child's operations itself, and adds its refund counter, logs,
    deletions and warmed accesses. A reverted child costs its parent the
    regular gas it used and a halted one its whole grant, and neither
    leaves anything else behind.
    """
    parent = set_up_frame(gas, setup, parent_effects)
    parent.gas_meter.refund_counter = parent_refund_counter
    before = meter_fields(parent.gas_meter)

    # A call charges the child's grant to the parent and lends the child
    # the whole reservoir.
    child_gas = min(grant, before.gas_left)
    gas.charge_gas(parent, Uint(child_gas))
    gas.drain_state_gas_reservoir(parent.gas_meter)
    child = fresh_frame(gas, child_gas, before.state_gas_left, child_effects)
    child_applied: List[MeterOp] = []
    regular, _, _ = apply_ops(gas, child, child_ops, child_applied)
    child.gas_meter.refund_counter = child_refund_counter
    exceptions = spec.module("vm.exceptions")
    if outcome == "revert":
        gas.restore_state_gas(child.gas_meter)
        child.error = exceptions.Revert()
    elif outcome == "halt":
        gas.restore_state_gas(child.gas_meter)
        gas.forfeit_remaining_gas(child.gas_meter)
        child.error = exceptions.OutOfGasError()

    spec.module("vm").incorporate_child(parent, child)

    # The same operations in one frame; a failed child leaves only the
    # regular gas it used, or its whole grant, spent.
    one_frame = set_up_frame(gas, setup)
    one_frame.gas_meter.refund_counter = parent_refund_counter
    if outcome == "success":
        apply_ops(gas, one_frame, child_applied)
        one_frame.gas_meter.refund_counter += child_refund_counter
        expected_effects = Effects(
            parent_effects.logs + child_effects.logs,
            parent_effects.accounts_to_delete
            | child_effects.accounts_to_delete,
            parent_effects.accessed_addresses
            | child_effects.accessed_addresses,
            parent_effects.accessed_storage_keys
            | child_effects.accessed_storage_keys,
        )
    else:
        spent = regular if outcome == "revert" else child_gas
        gas.charge_gas(one_frame, Uint(spent))
        expected_effects = parent_effects
    assert meter_fields(parent.gas_meter) == meter_fields(one_frame.gas_meter)
    assert parent.effects() == expected_effects


class ReservoirModel:
    """
    Reference model of the two pools, written from EIP-8037's counters
    ("Transaction-level gas accounting (reservoir model)" and "Gas
    accounting for halts and reverts"). The EIP leaves one way to write
    them, so this model has the spec's shape, and a rule both get wrong
    passes the machine. The properties above do not share that shape: a
    refund must undo its charge, and a child must cost what one frame
    running the same operations does.
    """

    def __init__(self, gas_left: int, reservoir: int) -> None:
        self.gas_left = gas_left
        self.reservoir = reservoir
        self.spilled = 0
        self.committed_spill = 0
        self.baseline = reservoir
        self.refund_counter = 0
        self.net_state = 0

    def charge_regular(self, amount: int) -> None:
        """Take a regular charge from `gas_left` only."""
        self.gas_left -= amount

    def charge_state(self, amount: int) -> None:
        """Take from the reservoir first and spill the rest."""
        from_reservoir = min(amount, self.reservoir)
        remainder = amount - from_reservoir
        self.reservoir -= from_reservoir
        self.gas_left -= remainder
        self.spilled += remainder
        self.net_state += amount

    def credit_refund(self, amount: int) -> None:
        """Credit `gas_left` up to the spill, then the reservoir."""
        from_gas_left = min(amount, self.spilled)
        self.gas_left += from_gas_left
        self.spilled -= from_gas_left
        self.reservoir += amount - from_gas_left
        self.net_state -= amount

    def commit(self) -> None:
        """Make the spill permanent and move the baseline down."""
        self.committed_spill += self.spilled
        self.spilled = 0
        self.baseline = self.reservoir

    def fields(self) -> MeterFields:
        """Return the model in the same shape as `meter_fields`."""
        return MeterFields(
            gas_left=self.gas_left,
            state_gas_left=self.reservoir,
            state_gas_baseline=self.baseline,
            refund_counter=self.refund_counter,
            state_gas_spilled=self.spilled,
            state_gas_committed_spill=self.committed_spill,
        )


# Refunds and state charges are drawn more often, so that refunds meet an
# outstanding spill and commits fold one in.
OPERATIONS = [
    "bump_refund_counter",
    "charge_regular",
    "charge_state",
    "charge_state",
    "commit",
    "credit_refund",
    "credit_refund",
]


class GasMeterMachine(RuleBasedStateMachine):
    """
    Drive a frame's `GasMeter` against `ReservoirModel` with charges,
    refunds and commits in any order the meter allows.
    """

    gas: ModuleType
    model: ReservoirModel

    @initialize(gas_left=pools(), reservoir=pools())
    def start_frame(self, gas_left: int, reservoir: int) -> None:
        """Enter a frame."""
        self.frame = fresh_frame(self.gas, gas_left, reservoir)
        self.model = ReservoirModel(gas_left, reservoir)
        self.grant_gas = gas_left
        self.grant_state = reservoir
        self.regular_total = 0

    @rule(data=st.data())
    def step(self, data: st.DataObject) -> None:
        """
        Run one operation. One rule draws them all, because Hypothesis
        switches whole rules off for a run, which left most runs without a
        refund.
        """
        name = data.draw(st.sampled_from(OPERATIONS))
        if name == "commit":
            self.commit()
        else:
            getattr(self, name)(data)

    def charge_regular(self, data: st.DataObject) -> None:
        """
        Make an affordable regular charge. A check or a charge of one gas
        more than `gas_left` fails, whatever the reservoir holds, and
        changes nothing.
        """
        available = self.model.gas_left
        amount = data.draw(
            st.one_of(
                st.sampled_from(sorted({0, available})),
                st.integers(min_value=0, max_value=available),
            )
        )
        self.gas.check_gas(self.frame, Uint(available))
        for too_much in (available + 1, available + self.model.reservoir + 1):
            with pytest.raises(self.gas.OutOfGasError):
                self.gas.check_gas(self.frame, Uint(too_much))
            with pytest.raises(self.gas.OutOfGasError):
                self.gas.charge_gas(self.frame, Uint(too_much))
        self.meter_matches_model()
        self.gas.charge_gas(self.frame, Uint(amount))
        self.model.charge_regular(amount)
        self.regular_total += amount

    def charge_state(self, data: st.DataObject) -> None:
        """
        Make an affordable state charge, often exactly at the reservoir,
        one past it, or the two pools combined. One gas more than both
        pools hold fails and changes nothing.
        """
        available = self.model.gas_left + self.model.reservoir
        edges = {
            0,
            available,
            min(self.model.reservoir, available),
            min(self.model.reservoir + 1, available),
        }
        amount = data.draw(
            st.one_of(
                st.sampled_from(sorted(edges)),
                st.integers(min_value=0, max_value=available),
            )
        )
        with pytest.raises(self.gas.OutOfGasError):
            self.gas.charge_state_gas(self.frame, Uint(available + 1))
        self.meter_matches_model()
        self.gas.charge_state_gas(self.frame, Uint(amount))
        self.model.charge_state(amount)

    def commit(self) -> None:
        """
        Commit the state gas charged so far. EIP-8037 has the top frame
        commit once, before any refund; the counters add up over more, so
        the machine commits whenever no refund has lifted the reservoir
        above its baseline.
        """
        if self.model.reservoir > self.model.baseline:
            return
        self.gas.commit_state_gas(self.frame.gas_meter)
        self.model.commit()

    def credit_refund(self, data: st.DataObject) -> None:
        """
        Credit a refund, often at or next to the current spill. A refund
        may exceed the frame's own charges.
        """
        spilled = self.model.spilled
        edges = sorted({0, spilled, spilled + 1, max(spilled - 1, 0)})
        amount = data.draw(
            st.one_of(
                st.sampled_from(edges),
                st.integers(min_value=0, max_value=AMOUNT_BOUND),
            )
        )
        self.gas.credit_state_gas_refund(self.frame.gas_meter, Uint(amount))
        self.model.credit_refund(amount)

    def bump_refund_counter(self, data: st.DataObject) -> None:
        """Change the refund counter, as `SSTORE` does."""
        delta = data.draw(st.integers(min_value=-(1 << 16), max_value=1 << 16))
        self.frame.gas_meter.refund_counter += delta
        self.model.refund_counter += delta

    @invariant()
    def meter_matches_model(self) -> None:
        """Every meter field agrees with the model."""
        assert meter_fields(self.frame.gas_meter) == self.model.fields()

    @invariant()
    def settlement_matches_net_state_gas(self) -> None:
        """`tx_state_gas_used` is state charges minus state refunds."""
        assert (
            self.gas.tx_state_gas_used(
                self.frame.gas_meter, Uint(self.grant_state)
            )
            == self.model.net_state
        )

    @invariant()
    def regular_gas_never_drifts(self) -> None:
        """
        The frame's regular gas always splits into `gas_left`, the spill
        and the regular charges, so none leaks into the reservoir.
        """
        fields = meter_fields(self.frame.gas_meter)
        assert (
            fields.gas_left
            + fields.state_gas_spilled
            + fields.state_gas_committed_spill
            + self.regular_total
            == self.grant_gas
        )


@targets(
    "vm.gas.charge_gas",
    "vm.gas.charge_state_gas",
    "vm.gas.check_gas",
    "vm.gas.commit_state_gas",
    "vm.gas.credit_state_gas_refund",
    "vm.gas.tx_state_gas_used",
)
def test_gas_meter_matches_model(
    gas: ModuleType, run_machine: Callable[..., None]
) -> None:
    """The gas meter agrees with the reference model on every sequence."""
    run_machine(GasMeterMachine, gas=gas)
