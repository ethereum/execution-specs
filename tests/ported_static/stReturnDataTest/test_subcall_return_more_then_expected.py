"""
Test a callee that returns more data than the caller's output area holds.

See https://github.com/ethereum/tests/issues/558.

Ported from:
state_tests/stReturnDataTest/subcallReturnMoreThenExpectedFiller.yml

@manually-enhanced: Do not overwrite. The eight hand-written calls are
parametrized by call opcode and by whether the callee returns or reverts,
and RETURNDATASIZE is now asserted to hold the full output.
"""

import pytest
from execution_testing import (
    Account,
    Alloc,
    Hash,
    Op,
    Opcode,
    StateTestFiller,
    Transaction,
)

REFERENCE_SPEC_GIT_PATH = "N/A"
REFERENCE_SPEC_VERSION = "N/A"

OUTPUT = bytes(
    Hash(0x1122334455667788991011121314151617181920212223242526272829303132)
    + Hash(0x3334353637383940414243444546474849505152535455565758596061626364)
)
OUTPUT_AREA_SIZE = 12
PRESET_VALUE = 0x60A7


@pytest.mark.ported_from(
    ["state_tests/stReturnDataTest/subcallReturnMoreThenExpectedFiller.yml"],
)
@pytest.mark.valid_from("Byzantium")
@pytest.mark.with_all_call_opcodes
@pytest.mark.parametrize(
    "callee_exit",
    [
        pytest.param(Op.RETURN, id="return"),
        pytest.param(Op.REVERT, id="revert"),
    ],
)
def test_subcall_return_more_then_expected(
    state_test: StateTestFiller,
    pre: Alloc,
    call_opcode: Opcode,
    callee_exit: Opcode,
) -> None:
    """
    Call a callee whose output overruns the caller's output area.

    Only the first OUTPUT_AREA_SIZE bytes are written to memory, but the
    return data buffer holds the whole output.
    """
    callee = pre.deploy_contract(
        code=Op.MSTORE(offset=0, value=OUTPUT[:32])
        + Op.MSTORE(offset=32, value=OUTPUT[32:])
        + callee_exit(offset=0, size=len(OUTPUT))
    )
    target = pre.deploy_contract(
        code=Op.POP(call_opcode(address=callee, ret_size=OUTPUT_AREA_SIZE))
        + Op.SSTORE(key=0, value=Op.MLOAD(offset=0))
        + Op.SSTORE(key=1, value=Op.RETURNDATASIZE)
        + Op.STOP,
        storage={0: PRESET_VALUE, 1: PRESET_VALUE},
    )

    tx = Transaction(sender=pre.fund_eoa(), to=target)

    written = OUTPUT[:OUTPUT_AREA_SIZE].ljust(32, b"\0")
    post = {
        target: Account(storage={0: int.from_bytes(written), 1: len(OUTPUT)})
    }

    state_test(pre=pre, post=post, tx=tx)
