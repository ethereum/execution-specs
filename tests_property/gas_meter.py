"""Strategies and helpers for driving an EIP-8037 `GasMeter` directly."""

from types import ModuleType, SimpleNamespace
from typing import Any, List, NamedTuple, Optional, Set, Tuple

from ethereum_types.numeric import Uint
from hypothesis import strategies as st

from .spec_api import gas_meter, state_gas_left
from .strategies import amounts, pools

MeterOp = Tuple[str, int]

CHARGES = ("regular", "state", "spill")
CHARGES_AND_REFUNDS = CHARGES + ("refund",)


class FrameStub:
    """
    Stand-in for `Evm` holding only what the gas functions and
    `incorporate_child` read.
    """

    def __init__(
        self, gas_meter: Any, effects: Optional["Effects"] = None
    ) -> None:
        self.gas_meter = gas_meter
        # Not a frame transaction, whose frames hold their own state gas.
        self.tx_env = SimpleNamespace(frame_context=None)
        self.error: Any = None
        effects = effects or NO_EFFECTS
        self.logs: Tuple[Any, ...] = effects.logs
        self.accounts_to_delete: Set[Any] = set(effects.accounts_to_delete)
        self.accessed_addresses: Set[Any] = set(effects.accessed_addresses)
        self.accessed_storage_keys: Set[Any] = set(
            effects.accessed_storage_keys
        )

    def effects(self) -> "Effects":
        """Return a copy of what the frame holds besides gas."""
        return Effects(
            self.logs,
            set(self.accounts_to_delete),
            set(self.accessed_addresses),
            set(self.accessed_storage_keys),
        )


class Effects(NamedTuple):
    """
    What a frame gathers besides gas. The merge only joins them, so small
    integers stand in for logs, addresses and storage keys.
    """

    logs: Tuple[int, ...]
    accounts_to_delete: Set[int]
    accessed_addresses: Set[int]
    accessed_storage_keys: Set[Tuple[int, int]]


NO_EFFECTS = Effects((), set(), set(), set())


def effects() -> st.SearchStrategy[Effects]:
    """Return what a frame gathered, from pools small enough to overlap."""
    item = st.integers(0, 5)
    return st.builds(
        Effects,
        st.lists(item, max_size=3).map(tuple),
        st.sets(item, max_size=3),
        st.sets(item, max_size=3),
        st.sets(st.tuples(item, item), max_size=3),
    )


def fresh_frame(
    gas: ModuleType,
    gas_left: int,
    reservoir: int,
    effects: Optional[Effects] = None,
) -> FrameStub:
    """Return a frame as it enters, with its baseline at the reservoir."""
    return FrameStub(gas_meter(gas, gas_left, reservoir), effects)


class MeterFields(NamedTuple):
    """Every `GasMeter` field as a plain int."""

    gas_left: int
    state_gas_left: int
    state_gas_baseline: int
    refund_counter: int
    state_gas_spilled: int
    state_gas_committed_spill: int


def meter_fields(meter: Any) -> MeterFields:
    """
    Read every field of `meter`, for exact comparisons. A fork with frame
    transactions keeps the state gas fields in the meter's reservoir.
    """
    reservoir = meter.reservoir if hasattr(meter, "reservoir") else meter
    return MeterFields(
        gas_left=int(meter.gas_left),
        state_gas_left=int(reservoir.state_gas_left),
        state_gas_baseline=int(reservoir.state_gas_baseline),
        refund_counter=int(meter.refund_counter),
        state_gas_spilled=int(reservoir.state_gas_spilled),
        state_gas_committed_spill=int(reservoir.state_gas_committed_spill),
    )


def op_lists(
    kinds: Tuple[str, ...], max_size: int = 12
) -> st.SearchStrategy[List[MeterOp]]:
    """Return sequences of `(kind, amount)` meter operations."""
    return st.lists(
        st.tuples(st.sampled_from(kinds), amounts()), max_size=max_size
    )


class FrameSetup(NamedTuple):
    """
    How a frame is brought to a random state: the pools it enters with,
    charges, a commit of those charges where `commit` is set, and then
    charges and refunds.
    """

    gas_left: int
    reservoir: int
    charges: List[MeterOp]
    commit: bool
    ops: List[MeterOp]


def frame_setups() -> st.SearchStrategy[FrameSetup]:
    """Return ways to bring a frame to a random state."""
    return st.builds(
        FrameSetup,
        pools(),
        pools(),
        op_lists(CHARGES, max_size=4),
        st.booleans(),
        op_lists(CHARGES_AND_REFUNDS, max_size=6),
    )


def set_up_frame(
    gas: ModuleType, setup: FrameSetup, effects: Optional[Effects] = None
) -> FrameStub:
    """Return a frame brought to the state `setup` describes."""
    frame = fresh_frame(gas, setup.gas_left, setup.reservoir, effects)
    apply_ops(gas, frame, setup.charges)
    if setup.commit:
        gas.commit_state_gas(frame.gas_meter)
    apply_ops(gas, frame, setup.ops)
    return frame


def apply_ops(
    gas: ModuleType,
    frame: FrameStub,
    ops: List[MeterOp],
    applied: Optional[List[MeterOp]] = None,
) -> Tuple[int, int, int]:
    """
    Apply meter operations and return the regular gas charged, state gas
    charged and state gas refunded.

    Each operation that runs is appended to `applied`, as a plain charge
    or refund of its final amount, so it can be replayed in another frame.
    """
    meter = frame.gas_meter
    regular = state = refunded = 0
    # Skip charges the pools cannot cover, where a real frame runs out.
    for kind, amount in ops:
        if kind == "regular":
            if int(meter.gas_left) < amount:
                continue
            gas.charge_gas(frame, Uint(amount))
            regular += amount
        elif kind == "spill":
            # Size the charge past the reservoir so the spill branch runs,
            # by a share of `gas_left` that seldom leaves the frame empty.
            kind = "state"
            amount = state_gas_left(meter) + amount % (int(meter.gas_left) + 1)
            gas.charge_state_gas(frame, Uint(amount))
            state += amount
        elif kind == "state":
            if int(meter.gas_left) + state_gas_left(meter) < amount:
                continue
            gas.charge_state_gas(frame, Uint(amount))
            state += amount
        elif kind == "refund":
            gas.credit_state_gas_refund(meter, Uint(amount))
            refunded += amount
        else:
            raise ValueError(f"unknown meter op: {kind}")
        if applied is not None:
            applied.append((kind, amount))
    return regular, state, refunded
