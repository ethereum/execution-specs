"""
Test RETURNDATASIZE after a call that succeeds, reverts or fails.

Ported from:
state_tests/stReturnDataTest/returndatasize_after_failing_callcodeFiller.json
state_tests/stReturnDataTest/returndatasize_after_failing_delegatecallFiller.json
state_tests/stReturnDataTest/returndatasize_after_failing_staticcallFiller.json
state_tests/stReturnDataTest/returndatasize_after_successful_callcodeFiller.json
state_tests/stReturnDataTest/returndatasize_after_successful_delegatecallFiller.json
state_tests/stReturnDataTest/returndatasize_after_successful_staticcallFiller.json

@manually-enhanced: Do not overwrite. Six fillers parametrized by call
opcode (plus CALL) and callee outcome. The failing fillers' bare REVERT only
failed through a stack underflow; it is now a REVERT with data, an INVALID
callee, and callees whose gas runs out at a chosen opcode or covers them
exactly.
"""

import pytest
from execution_testing import (
    Account,
    Alloc,
    Fork,
    Op,
    Opcode,
    StateTestFiller,
    Transaction,
)

REFERENCE_SPEC_GIT_PATH = "N/A"
REFERENCE_SPEC_VERSION = "N/A"

RETURN_SIZE = 6
PRESET_VALUE = 0xFFFFFFFF


@pytest.mark.ported_from(
    [
        "state_tests/stReturnDataTest/returndatasize_after_failing_callcodeFiller.json",  # noqa: E501
        "state_tests/stReturnDataTest/returndatasize_after_failing_delegatecallFiller.json",  # noqa: E501
        "state_tests/stReturnDataTest/returndatasize_after_failing_staticcallFiller.json",  # noqa: E501
        "state_tests/stReturnDataTest/returndatasize_after_successful_callcodeFiller.json",  # noqa: E501
        "state_tests/stReturnDataTest/returndatasize_after_successful_delegatecallFiller.json",  # noqa: E501
        "state_tests/stReturnDataTest/returndatasize_after_successful_staticcallFiller.json",  # noqa: E501
    ],
)
@pytest.mark.valid_from("Byzantium")
@pytest.mark.with_all_call_opcodes
@pytest.mark.parametrize(
    "outcome",
    [
        "success",
        "revert",
        "invalid",
        "zero_gas_call",
        "out_of_gas_on_memory_expansion",
        "exact_gas_with_memory_expansion",
        "out_of_gas_before_return",
        "exact_gas_without_memory_expansion",
    ],
)
def test_returndatasize_after_call(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    call_opcode: Opcode,
    outcome: str,
) -> None:
    """
    Store RETURNDATASIZE after a call to a callee with the given outcome.

    RETURN and REVERT both leave their output in the return data buffer;
    an exceptional halt, or a callee that cannot start, leaves it empty.
    RETURN has no static cost, so it only runs out of gas when it expands
    memory.
    """
    # RETURN pays to expand memory over the data it returns.
    expanding_return = Op.RETURN(
        offset=0, size=RETURN_SIZE, new_memory_size=RETURN_SIZE
    )
    # Memory already covers the data, so RETURN itself costs nothing.
    free_return = Op.RETURN(
        offset=0, size=RETURN_SIZE, old_memory_size=32, new_memory_size=32
    )
    expansion_cost = expanding_return.gas_cost(fork) - free_return.gas_cost(
        fork
    )
    assert expansion_cost > 0, "expansion and no-expansion cases collapsed"
    preexpanded_return = (
        Op.MSTORE(offset=0, value=0, new_memory_size=32) + free_return
    )

    # Gas forwarded to the callee; None forwards all of it.
    call_gas: int | None
    if outcome == "success":
        callee_code = expanding_return
        call_gas = None
        expected_size = RETURN_SIZE
    elif outcome == "revert":
        callee_code = Op.REVERT(offset=0, size=RETURN_SIZE)
        call_gas = None
        expected_size = RETURN_SIZE
    elif outcome == "invalid":
        callee_code = Op.INVALID
        call_gas = None
        expected_size = 0
    elif outcome == "zero_gas_call":
        # Not a single instruction of the callee runs.
        callee_code = expanding_return
        call_gas = 0
        expected_size = 0
    elif outcome == "out_of_gas_on_memory_expansion":
        # Covers the pushes but not the expansion.
        callee_code = expanding_return
        call_gas = expanding_return.gas_cost(fork) - 1
        expected_size = 0
    elif outcome == "exact_gas_with_memory_expansion":
        callee_code = expanding_return
        call_gas = expanding_return.gas_cost(fork)
        expected_size = RETURN_SIZE
    elif outcome == "out_of_gas_before_return":
        callee_code = preexpanded_return
        call_gas = preexpanded_return.gas_cost(fork) - 1
        expected_size = 0
    elif outcome == "exact_gas_without_memory_expansion":
        # Nothing is left for RETURN, which needs nothing.
        callee_code = preexpanded_return
        call_gas = preexpanded_return.gas_cost(fork)
        expected_size = RETURN_SIZE
    else:
        raise ValueError(f"Unknown outcome: {outcome}")

    callee = pre.deploy_contract(code=callee_code)
    if call_gas is None:
        call = call_opcode(address=callee)
    else:
        call = call_opcode(gas=call_gas, address=callee)

    target = pre.deploy_contract(
        code=Op.POP(call)
        + Op.SSTORE(key=0, value=Op.RETURNDATASIZE)
        + Op.STOP,
        storage={0: PRESET_VALUE},
    )

    tx = Transaction(sender=pre.fund_eoa(), to=target)

    post = {target: Account(storage={0: expected_size})}

    state_test(pre=pre, post=post, tx=tx)
