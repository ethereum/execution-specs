"""
The gas each opcode charges, against the framework.

Tests take an opcode's cost from the framework's `gas_cost(fork)`, which
prices it from metadata that describes the access: how far memory grows,
whether an address or key is warm, what a slot held. Here the access is
set up to match the metadata and the opcode is run in the spec: the frame
must finish on exactly the gas the framework prices and run out on one
less, and earn the refund the framework prices.
"""

from dataclasses import dataclass, field
from typing import Any, Callable, Dict, Iterable, List, Optional, Set

import pytest
from ethereum_types.enum import UintEnum
from execution_testing import (
    Address,
    Bytecode,
    Op,
    compute_create2_address,
    compute_create_address,
)
from execution_testing.forks import Fork
from hypothesis import given
from hypothesis import strategies as st

from ethereum_spec_tools.forks import Hardfork

from .forks import SPEC_PACKAGES, requires, targets
from .spec_api import add_account, block_state_with, run_code, set_storage
from .strategies import DELEGATION_PREFIX, RETAINED_FRACTION

CALLER = b"\x0c" * 20
# The account whose code is the opcode under test.
CONTRACT = b"\x0a" * 20
CONTRACT_NONCE = 1
# The account an opcode reads, calls or pays.
TARGET = b"\x7a" * 20
DELEGATE = b"\xde" * 20
SLOT = 1

# EIP-8141: these read the frame transaction they run in, and halt in any
# other, so what they charge is not checked here.
FRAME_OPCODES = [
    Op.APPROVE,
    Op.TXPARAM,
    Op.FRAMEDATALOAD,
    Op.FRAMEDATACOPY,
    Op.FRAMEPARAM,
    Op.SIGPARAM,
    Op.SIGDATACOPY,
]
FRAME_ARGUMENTS = 0x10
AMPLE_GAS = 100_000
# What a call asks to forward: nothing, one gas, and more than any frame
# can hold.
FORWARDED = [0, 1, 2**64]
# Gas on top of what the code costs, enough for a call to forward some.
SPARE = 6400
OPCODES = [
    opcode
    for opcode in Op
    if any(opcode in fork.valid_opcodes() for fork in SPEC_PACKAGES)
    and opcode not in FRAME_OPCODES
]
CONSTANT_OPCODES = [opcode for opcode in OPCODES if not opcode.metadata]
PRICED_BY_METADATA = [opcode for opcode in OPCODES if opcode.metadata]


@dataclass
class Scenario:
    """An opcode's arguments and metadata, and the state they describe."""

    arguments: Dict[str, Any] = field(default_factory=dict)
    metadata: Dict[str, Any] = field(default_factory=dict)
    # Code that runs before the opcode to bring about what it describes,
    # and after it.
    before: Bytecode = field(default_factory=Bytecode)
    after: Bytecode = field(default_factory=Bytecode)
    contract_balance: int = 0
    # Whether the contract holds less than its call sends, so the call
    # is charged and never starts.
    unaffordable: bool = False
    # What a call leaves on the stack: 1 where it succeeds.
    result: Optional[int] = None
    target_code: Optional[bytes] = None
    # Whether the target exists with no code, nonce or balance.
    target_empty: bool = False
    # Addresses that hold a balance and nothing else.
    funded: Set[bytes] = field(default_factory=set)
    storage: Dict[int, int] = field(default_factory=dict)
    warm_addresses: Set[bytes] = field(default_factory=set)
    warm_storage_keys: Set[int] = field(default_factory=set)
    # The gas a call asks to forward to its callee.
    forwarded_gas: int = 0


def constant_code(opcode: Op) -> Bytecode:
    """Return code that runs `opcode` once, on a stack of zeros."""
    if opcode == Op.JUMP:
        return Op.JUMP(pc=3) + Op.JUMPDEST
    if opcode in (Op.DUPN, Op.SWAPN):
        return Op.PUSH1(0) * 20 + opcode[17]
    if opcode == Op.EXCHANGE:
        return Op.PUSH1(0) * 20 + opcode[1, 2]
    if opcode.data_portion_length:
        return opcode(0)
    if opcode.kwargs:
        arguments: Dict[str, Any] = dict.fromkeys(opcode.kwargs, 0)
        return opcode(**arguments)
    return Op.PUSH1(0) * (opcode.min_stack_height or 0) + opcode


# Where an access starts: around a word boundary, and far enough out for
# the cost of memory to grow faster than its size.
MEMORY_OFFSETS = [0, 1, 31, 32, 100, 2000]
# How many bytes the callee that `RETURNDATACOPY` reads from returns.
RETURNED = 70


def return_data(fork: Fork, scenario: Scenario) -> None:
    """Call a target that returns `RETURNED` bytes, before the opcode."""
    callee = Op.RETURN(offset=0, size=RETURNED, new_memory_size=RETURNED)
    scenario.target_code = bytes(callee)
    # The callee is given exactly the gas its code costs, and uses it up.
    scenario.before += Op.STATICCALL(
        gas=callee.gas_cost(fork),
        address=TARGET,
        address_warm=False,
        inner_call_cost=callee.gas_cost(fork),
    )


def grow_memory(
    draw: st.DrawFn, fork: Fork, opcode: Op, scenario: Scenario
) -> None:
    """Point the opcode at memory, some of it already paid for."""
    arguments, metadata = scenario.arguments, scenario.metadata
    paid = draw(st.sampled_from([0, 32, 96]))
    if paid:
        scenario.before += Op.MSTORE(
            offset=paid - 32, value=0, new_memory_size=paid
        )
    offset = draw(st.sampled_from(MEMORY_OFFSETS))
    size = draw(st.sampled_from([0, 1, 32, 33, RETURNED]))
    if opcode == Op.RETURNDATACOPY:
        return_data(fork, scenario)

    # An access of no bytes grows nothing, wherever it points.
    ends = [offset + size if size else 0]
    if opcode in (Op.MLOAD, Op.MSTORE):
        arguments["offset"] = offset
        ends = [offset + 32]
    elif opcode == Op.MSTORE8:
        arguments["offset"] = offset
        ends = [offset + 1]
    elif "args_offset" in opcode.kwargs:
        ret_offset = draw(st.sampled_from([0, 64, 200]))
        ret_size = draw(st.sampled_from([0, 32]))
        arguments.update(
            args_offset=offset,
            args_size=size,
            ret_offset=ret_offset,
            ret_size=ret_size,
        )
        ends.append(ret_offset + ret_size if ret_size else 0)
    elif opcode == Op.MCOPY:
        # A copy grows memory to the end of what it reads as well.
        source = draw(st.sampled_from(MEMORY_OFFSETS))
        arguments.update(dest_offset=offset, offset=source, size=size)
        ends.append(source + size if size else 0)
    elif "dest_offset" in opcode.kwargs:
        arguments.update(dest_offset=offset, size=size)
    else:
        arguments.update(offset=offset, size=size)

    metadata.update(old_memory_size=paid, new_memory_size=max(paid, *ends))
    if "data_size" in opcode.metadata:
        metadata["data_size"] = size
    if "init_code_size" in opcode.metadata:
        metadata["init_code_size"] = size


def write_storage(draw: st.DrawFn, fork: Fork, scenario: Scenario) -> None:
    """
    Give the slot a value before the transaction and, when it differs,
    another one before the opcode writes a third.
    """
    metadata = scenario.metadata
    values = st.sampled_from([0, 1, 2])
    original, current, new = draw(values), draw(values), draw(values)
    if original:
        scenario.storage[SLOT] = original
    if current != original:
        # Only an earlier write in the transaction changes the slot, and
        # that write is priced as well.
        scenario.before += Op.SSTORE(
            key=SLOT,
            value=current,
            key_warm=metadata["key_warm"],
            original_value=original,
            new_value=current,
        )
        metadata.update(key_warm=True, current_value=current)
    scenario.arguments["value"] = new
    metadata.update(original_value=original, new_value=new)
    # EIP-2200: `SSTORE` fails unless more gas than the call stipend is
    # left, so the code after it costs that much.
    scenario.after += Op.JUMPDEST * fork.call_value_stipend()


def call_target(
    draw: st.DrawFn,
    fork: Fork,
    opcode: Op,
    scenario: Scenario,
    unaffordable: Optional[bool],
) -> None:
    """
    Call an account that may be missing, funded or delegated, with a
    value the contract holds or, where `unaffordable` is not False, may
    not hold.
    """
    metadata = scenario.metadata
    # A request of one gas, and one no frame can hold.
    scenario.forwarded_gas = draw(st.sampled_from(FORWARDED))
    scenario.arguments["gas"] = scenario.forwarded_gas
    value = 0
    if "value" in opcode.kwargs:
        value = 1 if unaffordable else draw(st.sampled_from([0, 1]))
        scenario.arguments["value"] = value
        if unaffordable is None:
            unaffordable = draw(st.booleans())
        # A call of no value is one any contract can afford, and a
        # contract that holds exactly the value can afford it too.
        scenario.unaffordable = bool(value) and unaffordable
        if not scenario.unaffordable:
            scenario.contract_balance += value
        metadata["value_transfer"] = bool(value)
    # The callee has no code to fail in.
    scenario.result = 0 if scenario.unaffordable else 1

    exist(draw, fork, scenario)
    if fork.is_eip_enabled(7702) and draw(st.booleans()):
        scenario.target_code = DELEGATION_PREFIX + DELEGATE
        delegate_warm = draw(st.booleans())
        if delegate_warm:
            scenario.warm_addresses.add(DELEGATE)
        metadata.update(
            delegated_address=True, delegated_address_warm=delegate_warm
        )
    if opcode == Op.CALL:
        metadata["account_new"] = comes_into_being(
            fork, scenario, transfers=bool(value)
        )


def exist(draw: st.DrawFn, fork: Fork, scenario: Scenario) -> None:
    """Leave the target missing, or have it exist, empty where it can."""
    kinds = ["missing", "funded"]
    # EIP-7523: no empty account exists from the merge on.
    if not fork.header_zero_difficulty_required():
        kinds.append("empty")
    kind = draw(st.sampled_from(kinds))
    if kind == "missing":
        return
    scenario.target_code = b""
    scenario.target_empty = kind == "empty"


def comes_into_being(
    fork: Fork, scenario: Scenario, *, transfers: bool
) -> bool:
    """
    Say whether the target is charged as a new account: one that does not
    exist yet and, from EIP-161, that is also sent value. From EIP-161 an
    empty account counts as one that does not exist.
    """
    if scenario.target_empty:
        return transfers and fork.is_eip_enabled(161)
    if scenario.target_code is not None:
        return False
    return transfers or not fork.is_eip_enabled(161)


def create_account(draw: st.DrawFn, opcode: Op, scenario: Scenario) -> None:
    """Create with or without value, at an address that may hold a balance."""
    value = draw(st.sampled_from([0, 1]))
    scenario.arguments["value"] = value
    scenario.contract_balance += value
    if draw(st.booleans()):
        return
    # An account that already exists is not paid for again.
    if opcode == Op.CREATE:
        created = compute_create_address(
            address=CONTRACT, nonce=CONTRACT_NONCE
        )
    elif opcode == Op.CREATE2:
        # The init code is the memory the opcode reads, which is all zero.
        init_code = bytes(scenario.arguments["size"])
        created = compute_create2_address(CONTRACT, 0, init_code)
    else:
        raise ValueError(f"not a creation: {opcode}")
    scenario.funded.add(bytes(created))
    scenario.metadata["account_new"] = False


@st.composite
def scenarios(
    draw: st.DrawFn,
    fork: Fork,
    opcode: Op,
    unaffordable: Optional[bool] = None,
) -> Scenario:
    """
    Draw what `opcode` accesses, with the metadata that describes it. A
    call sends value its contract may not hold, or does not hold where
    `unaffordable` is set.
    """
    scenario = Scenario(arguments=dict.fromkeys(opcode.kwargs, 0))
    metadata = scenario.metadata

    if "new_memory_size" in opcode.metadata:
        grow_memory(draw, fork, opcode, scenario)
    if "address_warm" in opcode.metadata:
        scenario.arguments["address"] = TARGET
        metadata["address_warm"] = draw(st.booleans())
        if metadata["address_warm"]:
            scenario.warm_addresses.add(TARGET)
    if "key_warm" in opcode.metadata:
        scenario.arguments["key"] = SLOT
        metadata["key_warm"] = draw(st.booleans())
        if metadata["key_warm"]:
            scenario.warm_storage_keys.add(SLOT)

    if opcode == Op.EXP:
        metadata["exponent"] = draw(
            st.sampled_from([0, 1, 255, 256, 2**64, 2**255])
        )
    elif opcode == Op.SSTORE:
        write_storage(draw, fork, scenario)
    elif "inner_call_cost" in opcode.metadata:
        call_target(draw, fork, opcode, scenario, unaffordable)
    elif "init_code_size" in opcode.metadata:
        create_account(draw, opcode, scenario)
    elif opcode == Op.SELFDESTRUCT:
        scenario.contract_balance = draw(st.sampled_from([0, 1]))
        exist(draw, fork, scenario)
        metadata["account_new"] = comes_into_being(
            fork, scenario, transfers=scenario.contract_balance > 0
        )
        # A frame's first `SELFDESTRUCT` earns the refund, where there
        # is one.
        metadata["self_destructed_account"] = (
            fork.gas_costs().REFUND_SELF_DESTRUCT > 0
        )
    return scenario


def code_of(opcode: Op, scenario: Scenario) -> Bytecode:
    """Return the code that runs `opcode` as the scenario describes."""
    if opcode == Op.EXP:
        priced = opcode.with_metadata(**scenario.metadata)
        body = Op.PUSH32(scenario.metadata["exponent"]) + Op.PUSH1(2) + priced
    else:
        body = opcode(**scenario.arguments, **scenario.metadata)
    return scenario.before + body + scenario.after


def run(
    spec: Hardfork,
    code: Bytecode,
    scenario: Scenario,
    *,
    gas: int,
    reservoir: int = 0,
) -> Any:
    """Run `code` in the state the scenario describes."""
    block_state = block_state_with(
        spec.module("state_tracker"), CALLER, nonce=1, balance=0
    )
    add_account(
        block_state,
        CONTRACT,
        nonce=CONTRACT_NONCE,
        balance=scenario.contract_balance,
        code=bytes(code),
    )
    if scenario.target_empty:
        add_account(block_state, TARGET, nonce=0, balance=0)
    elif scenario.target_code is not None:
        add_account(
            block_state, TARGET, nonce=1, balance=1, code=scenario.target_code
        )
    for address in scenario.funded:
        add_account(block_state, address, nonce=0, balance=1)
    for key, value in scenario.storage.items():
        set_storage(block_state, CONTRACT, key, value)
    return run_code(
        spec,
        block_state,
        bytes(code),
        caller=CALLER,
        address=CONTRACT,
        gas=gas,
        state_gas=reservoir,
        warm_addresses=scenario.warm_addresses,
        warm_storage_keys=scenario.warm_storage_keys,
    )


def check_charge(
    fork: Fork,
    spec: Hardfork,
    code: Bytecode,
    scenario: Scenario,
) -> None:
    """
    Run `code` on exactly the gas the framework prices and on one less,
    with each size of state gas reservoir that changes who pays.
    """
    # EIP-8037: state gas comes out of a reservoir first, and out of the
    # frame's gas for what the reservoir lacks.
    state_gas = code.state_cost(fork)
    for reservoir in reservoirs(state_gas):
        try:
            check_charge_with(fork, spec, code, scenario, reservoir)
        except AssertionError as error:
            raise AssertionError(f"reservoir {reservoir}: {error}") from error


def check_charge_with(
    fork: Fork,
    spec: Hardfork,
    code: Bytecode,
    scenario: Scenario,
    reservoir: int,
) -> None:
    """Check the charge in a frame that enters with `reservoir`."""
    exceptions = spec.module("vm.exceptions")
    total = code.gas_cost(fork)
    state_gas = code.state_cost(fork)
    # Before EIP-150 a call must hold all the gas it asks to forward.
    # From it on the callee gets at most all but a 64th of what is left,
    # which is nothing on exactly the gas the call costs.
    upfront = 0 if fork.is_eip_enabled(150) else scenario.forwarded_gas
    needed = total - min(state_gas, reservoir) + upfront

    exact = run(spec, code, scenario, gas=needed, reservoir=reservoir)
    # `REVERT` ends the frame without running out of gas.
    reverted = getattr(exceptions, "Revert", ())
    assert exact.error is None or isinstance(exact.error, reverted), (
        f"{needed} gas did not cover the code: {exact.error!r}"
    )
    # EIP-8037: a state gas refund goes back to the gas that paid for it,
    # not to the refund counter.
    state_refund = code.state_refund(fork)
    assert exact.refund == code.refund(fork) - state_refund
    if scenario.result is not None:
        assert exact.stack[-1] == scenario.result
    # A call that never starts gives back the state gas it was charged
    # for the account it would have made.
    returned = state_gas if scenario.unaffordable else state_refund
    # What comes back fills the frame's gas up to what the charge took
    # from it, and the reservoir with the rest.
    to_gas_left = min(returned, state_gas - min(state_gas, reservoir))
    unspent = reservoir - min(state_gas, reservoir)
    assert exact.state_gas_left == unspent + returned - to_gas_left
    # A call that sends value hands its callee a stipend on top of the
    # charge, and this callee returns it untouched.
    stipend = 0
    if scenario.metadata.get("value_transfer"):
        stipend = fork.call_value_stipend()
    if state_refund:
        assert exact.gas_left == to_gas_left
    else:
        # The callee has no code, or never starts, so the gas it was
        # given comes back.
        back = stipend + upfront + to_gas_left
        assert exact.gas_left == back
        if scenario.forwarded_gas:
            # With gas to spare, whatever the call forwards comes back
            # too. How much it may forward is `test_gas.py`'s to check.
            roomy = run(
                spec, code, scenario, gas=needed + SPARE, reservoir=reservoir
            )
            assert roomy.error is None
            assert roomy.gas_left == SPARE + back
            assert roomy.stack[-1] == scenario.result

    # A state gas refund pays for the code after it, so less than the sum
    # of the charges can be enough.
    if needed > 0 and not state_refund:
        short = run(spec, code, scenario, gas=needed - 1, reservoir=reservoir)
        assert isinstance(short.error, exceptions.OutOfGasError), (
            f"the code ran on {needed - 1} gas"
        )


def priced_by(opcode: Op) -> Callable[[Fork], bool]:
    """Return the condition that a fork has `opcode`."""
    return lambda fork: opcode in fork.valid_opcodes()


def each(opcodes: Iterable[Op]) -> List[Any]:
    """Return each opcode as a parameter for the forks that have it."""
    return [
        pytest.param(
            opcode, id=opcode._name_, marks=requires(priced_by(opcode))
        )
        for opcode in opcodes
    ]


def test_constant_opcodes_charge_what_the_framework_prices(
    fork: Fork, spec: Hardfork
) -> None:
    """
    Every opcode of the fork whose cost is fixed charges that cost, with
    the pushes that fill its stack.
    """
    opcodes = [
        opcode for opcode in CONSTANT_OPCODES if opcode in fork.valid_opcodes()
    ]
    assert opcodes
    for opcode in opcodes:
        try:
            check_charge(fork, spec, constant_code(opcode), Scenario())
        except AssertionError as error:
            raise AssertionError(f"{opcode._name_}: {error}") from error


def test_opcodes_match_the_framework(fork: Fork, spec: Hardfork) -> None:
    """
    A fork has exactly the opcodes the framework lists for it, so none
    goes unpriced here because only the spec has it.
    """
    spec_opcodes = {
        opcode.value for opcode in spec.module("vm.instructions").Ops
    }
    assert spec_opcodes == {opcode.int() for opcode in fork.valid_opcodes()}


@pytest.mark.parametrize("opcode", each(FRAME_OPCODES))
def test_frame_opcodes_halt_outside_a_frame_transaction(
    spec: Hardfork, opcode: Op
) -> None:
    """
    An opcode that reads its frame transaction halts in a transaction of
    another type, whatever it asks for and however much gas it has, and
    is still an opcode there.
    """
    exceptions = spec.module("vm.exceptions")
    passes_for = (exceptions.OutOfGasError, exceptions.InvalidOpcode)
    selectors = [
        int(selector)
        for enum in vars(spec.module("vm.instructions.frame")).values()
        if isinstance(enum, type) and issubclass(enum, UintEnum)
        for selector in enum
    ]
    assert max(selectors) < FRAME_ARGUMENTS - 1
    # Each argument in turn takes every value that selects a parameter,
    # a frame or a signature, and one past them.
    for name in opcode.kwargs:
        for value in range(FRAME_ARGUMENTS):
            arguments: Dict[str, Any] = dict.fromkeys(opcode.kwargs, 0)
            arguments[name] = value
            ended = run(spec, opcode(**arguments), Scenario(), gas=AMPLE_GAS)
            assert isinstance(ended.error, exceptions.ExceptionalHalt), (
                f"{arguments} ended with {ended.error!r}"
            )
            assert not isinstance(ended.error, passes_for), repr(ended.error)


@pytest.mark.parametrize("opcode", each(PRICED_BY_METADATA))
@given(data=st.data())
def test_opcode_charge_matches_the_framework(
    fork: Fork, spec: Hardfork, opcode: Op, data: st.DataObject
) -> None:
    """
    An opcode whose cost depends on what it accesses charges what the
    framework prices for that access, and earns the refund it prices.
    """
    scenario = data.draw(scenarios(fork, opcode))
    check_charge(fork, spec, code_of(opcode, scenario), scenario)


@pytest.mark.parametrize("opcode", each([Op.CALL, Op.CALLCODE]))
@given(data=st.data())
def test_a_call_the_contract_cannot_afford_hands_its_gas_back(
    fork: Fork, spec: Hardfork, opcode: Op, data: st.DataObject
) -> None:
    """
    A call that sends more than its contract holds is charged as any
    other, never starts, and hands back the gas it would have forwarded
    and, from EIP-8037 on, the state gas for the account it would have
    made, whatever its target is.
    """
    scenario = data.draw(scenarios(fork, opcode, unaffordable=True))
    assert scenario.unaffordable
    for forwarded in FORWARDED:
        scenario.forwarded_gas = scenario.arguments["gas"] = forwarded
        check_charge(fork, spec, code_of(opcode, scenario), scenario)


@requires(lambda fork: fork.is_eip_enabled(2200))
@pytest.mark.parametrize("gas_left", ["stipend", "above_stipend"])
def test_sstore_needs_more_gas_than_the_stipend(
    fork: Fork, spec: Hardfork, gas_left: str
) -> None:
    """
    EIP-2200: `SSTORE` fails unless more gas than the call stipend is
    left, however little it charges.
    """
    arguments = Op.PUSH1(0) + Op.PUSH1(SLOT)
    # A write that changes nothing is the cheapest one.
    write = Op.SSTORE.with_metadata(key_warm=True, new_value=0)
    padding = fork.call_value_stipend() - write.gas_cost(fork)
    assert padding > 0
    assert Op.JUMPDEST.gas_cost(fork) == 1
    if gas_left == "above_stipend":
        padding += 1
    elif gas_left != "stipend":
        raise ValueError(f"unknown gas left: {gas_left}")
    code = arguments + write + Op.JUMPDEST * padding
    # EIP-8037: the check counts the frame's gas only, so a reservoir of
    # state gas does not help.
    reservoir = 0
    if fork.state_gas_reservoir_enabled():
        reservoir = fork.call_value_stipend()

    frame = run(
        spec,
        code,
        Scenario(warm_storage_keys={SLOT}),
        gas=code.gas_cost(fork),
        reservoir=reservoir,
    )

    if gas_left == "stipend":
        out_of_gas = spec.module("vm.exceptions").OutOfGasError
        assert isinstance(frame.error, out_of_gas)
    else:
        assert frame.error is None


# A write to a slot that held nothing, which costs state gas.
NEW_SLOT = Op.SSTORE(
    key=SLOT, value=1, key_warm=False, original_value=0, new_value=1
)
# How a frame fails after that write: it gives up, it halts, or, as a
# creation, it returns code the chain does not accept (EIP-3541).
REVERTS = NEW_SLOT + Op.REVERT(offset=0, size=0)
HALTS = NEW_SLOT + Op.INVALID
DEPOSITS_INVALID_CODE = (
    NEW_SLOT
    + Op.MSTORE8(offset=0, value=0xEF, new_memory_size=1)
    + Op.RETURN(offset=0, size=1)
)


def reservoirs(state_gas: int) -> List[int]:
    """Return each size of reservoir that changes who pays `state_gas`."""
    return sorted({0, state_gas // 2, state_gas, 2 * state_gas})


@targets("vm.interpreter.process_call")
@requires(lambda fork: fork.state_gas_reservoir_enabled())
@pytest.mark.parametrize("callee", [REVERTS, HALTS], ids=["reverts", "halts"])
def test_a_callee_that_fails_hands_back_its_state_gas(
    fork: Fork, spec: Hardfork, callee: Bytecode
) -> None:
    """
    EIP-8037: a callee that writes state and then fails leaves its caller
    the reservoir it entered with, whichever pool the write drew from. It
    costs the caller the gas the callee used: what its code costs where
    it reverts, and all it was given where it halts.
    """
    state_gas = callee.state_cost(fork)
    assert state_gas > 0
    # Enough to pay for the write from the callee's gas alone, with more
    # than the stipend left that `SSTORE` asks for.
    given = callee.gas_cost(fork) + 2 * fork.call_value_stipend()
    used = given if callee is HALTS else callee.execution_cost(fork)
    code = Op.CALL(
        gas=given,
        address=TARGET,
        address_warm=False,
        inner_call_cost=used,
    )
    # With this much to spare the call can forward all it is asked to.
    spare = 2 * given
    scenario = Scenario(target_code=bytes(callee))
    for reservoir in reservoirs(state_gas):
        frame = run(
            spec,
            code,
            scenario,
            gas=code.gas_cost(fork) + spare,
            reservoir=reservoir,
        )
        assert frame.error is None
        assert frame.stack[-1] == 0
        assert frame.gas_left == spare, f"reservoir {reservoir}"
        assert frame.state_gas_left == reservoir


@targets("vm.interpreter.process_call")
@requires(lambda fork: fork.state_gas_reservoir_enabled())
def test_a_call_that_fails_gets_back_the_state_gas_for_its_account(
    fork: Fork, spec: Hardfork
) -> None:
    """
    EIP-8037: a call that sends value to an account that does not exist
    is charged state gas for it, and gets that back when the callee
    fails. The callee here is a precompile given only the stipend, which
    is less than it costs, and it uses the stipend up.
    """
    precompile = Address(1)
    assert precompile in fork.precompiles()
    assert fork.call_value_stipend() < fork.gas_costs().PRECOMPILE_ECRECOVER
    code = Op.CALL(
        gas=0,
        address=precompile,
        value=1,
        address_warm=True,
        value_transfer=True,
        account_new=True,
    )
    state_gas = code.state_cost(fork)
    assert state_gas > 0
    scenario = Scenario(contract_balance=1, warm_addresses={bytes(precompile)})
    for reservoir in reservoirs(state_gas):
        spilled = state_gas - min(state_gas, reservoir)
        frame = run(
            spec,
            code,
            scenario,
            gas=code.execution_cost(fork) + spilled,
            reservoir=reservoir,
        )
        assert frame.error is None
        assert frame.stack[-1] == 0
        # What the charge took from the frame's gas comes back to it.
        assert frame.gas_left == spilled, f"reservoir {reservoir}"
        assert frame.state_gas_left == reservoir


@targets("vm.interpreter.process_call")
@requires(lambda fork: fork.state_gas_reservoir_enabled())
@pytest.mark.parametrize(
    "init_code",
    [REVERTS, HALTS, DEPOSITS_INVALID_CODE],
    ids=["reverts", "halts", "deposits_invalid_code"],
)
def test_failed_creation_returns_its_state_gas(
    fork: Fork, spec: Hardfork, init_code: Bytecode
) -> None:
    """
    EIP-8037: a creation whose init code writes state and then fails, or
    returns code that cannot be deposited, gets back the state gas for
    its new account and leaves the reservoir as it was. It keeps the gas
    the init code did not use where that reverts, and otherwise only the
    64th it held back.
    """
    size = len(init_code)
    assert size <= 32
    word = int.from_bytes(bytes(init_code).ljust(32, b"\x00"), "big")
    for opcode in fork.create_opcodes():
        code = Op.MSTORE(offset=0, value=word, new_memory_size=32) + opcode(
            value=0,
            offset=0,
            size=size,
            init_code_size=size,
            old_memory_size=32,
            new_memory_size=32,
        )
        state_gas = code.state_cost(fork)
        assert state_gas > 0
        # What is left once the creation is paid for, of which the init
        # code gets all but a 64th: enough for its write from gas alone.
        spare = 2 * init_code.gas_cost(fork)
        kept = spare // RETAINED_FRACTION
        if init_code is REVERTS:
            kept = spare - init_code.execution_cost(fork)
        for reservoir in reservoirs(state_gas):
            spilled = state_gas - min(state_gas, reservoir)
            frame = run(
                spec,
                code,
                Scenario(),
                gas=code.execution_cost(fork) + spilled + spare,
                reservoir=reservoir,
            )
            assert frame.error is None
            assert frame.stack[-1] == 0
            assert frame.gas_left == kept + spilled, f"reservoir {reservoir}"
            assert frame.state_gas_left == reservoir


@requires(lambda fork: fork.is_eip_enabled(3860))
@pytest.mark.parametrize("size", ["at_limit", "above_limit"])
def test_creation_init_code_limit(
    fork: Fork, spec: Hardfork, size: str
) -> None:
    """
    EIP-3860: a creation whose init code is exactly the largest allowed
    charges what the framework prices, and one byte more fails whatever
    gas it has.
    """
    limit = fork.max_initcode_size()
    if size == "at_limit":
        init_code_size = limit
    elif size == "above_limit":
        init_code_size = limit + 1
    else:
        raise ValueError(f"unknown size: {size}")
    for opcode in fork.create_opcodes():
        scenario = Scenario()
        code = opcode(
            value=0,
            offset=0,
            size=init_code_size,
            init_code_size=init_code_size,
            new_memory_size=init_code_size,
        )
        if size == "at_limit":
            check_charge(fork, spec, code, scenario)
            continue
        total = code.gas_cost(fork)
        frame = run(spec, code, scenario, gas=2 * total, reservoir=total)
        out_of_gas = spec.module("vm.exceptions").OutOfGasError
        assert isinstance(frame.error, out_of_gas)


@requires(priced_by(Op.RETURNDATACOPY))
@pytest.mark.parametrize("end", ["at_end", "past_end"])
def test_returndatacopy_stays_within_the_return_data(
    fork: Fork, spec: Hardfork, end: str
) -> None:
    """
    EIP-211: copying up to the last byte of the return data charges what
    the framework prices, and reading one byte past it fails.
    """
    if end == "at_end":
        offset = RETURNED - 1
    elif end == "past_end":
        offset = RETURNED
    else:
        raise ValueError(f"unknown end: {end}")
    scenario = Scenario()
    return_data(fork, scenario)
    code = scenario.before + Op.RETURNDATACOPY(
        dest_offset=0, offset=offset, size=1, data_size=1, new_memory_size=1
    )
    if end == "at_end":
        check_charge(fork, spec, code, scenario)
        return
    frame = run(spec, code, scenario, gas=2 * code.gas_cost(fork))
    out_of_bounds = spec.module("vm.exceptions").OutOfBoundsRead
    assert isinstance(frame.error, out_of_bounds)
