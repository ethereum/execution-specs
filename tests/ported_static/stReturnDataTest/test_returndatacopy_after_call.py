"""
Test RETURNDATACOPY of the data a callee returned or reverted with.

Ported from:
state_tests/stReturnDataTest/returndatacopy_after_successful_callcodeFiller.json
state_tests/stReturnDataTest/returndatacopy_after_successful_delegatecallFiller.json
state_tests/stReturnDataTest/returndatacopy_after_successful_staticcallFiller.json
state_tests/stReturnDataTest/returndatacopy_following_callFiller.json
state_tests/stReturnDataTest/returndatacopy_following_revertFiller.json
state_tests/stReturnDataTest/returndatacopy_after_revert_in_staticcallFiller.json

@manually-enhanced: Do not overwrite. Six fillers parametrized by call
opcode and by whether the callee returns or reverts. Every callee outputs
its CALLER, so the copied word also shows the call context; the CALLCODE,
CALL and CALL-revert fillers output a constant.
"""

import pytest
from execution_testing import (
    EOA,
    Account,
    Address,
    Alloc,
    Op,
    Opcode,
    StateTestFiller,
    Transaction,
)

REFERENCE_SPEC_GIT_PATH = "N/A"
REFERENCE_SPEC_VERSION = "N/A"

PRESET_VALUE = 0xFFFFFFFFFFFF


@pytest.mark.ported_from(
    [
        "state_tests/stReturnDataTest/returndatacopy_after_successful_callcodeFiller.json",  # noqa: E501
        "state_tests/stReturnDataTest/returndatacopy_after_successful_delegatecallFiller.json",  # noqa: E501
        "state_tests/stReturnDataTest/returndatacopy_after_successful_staticcallFiller.json",  # noqa: E501
        "state_tests/stReturnDataTest/returndatacopy_following_callFiller.json",  # noqa: E501
        "state_tests/stReturnDataTest/returndatacopy_following_revertFiller.json",  # noqa: E501
        "state_tests/stReturnDataTest/returndatacopy_after_revert_in_staticcallFiller.json",  # noqa: E501
    ],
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
def test_returndatacopy_after_call(
    state_test: StateTestFiller,
    pre: Alloc,
    call_opcode: Opcode,
    callee_exit: Opcode,
) -> None:
    """
    Copy the 32 bytes a callee returned or reverted with and store them.

    The callee returns its CALLER: the transaction sender under DELEGATECALL,
    which keeps the calling frame's caller, and the calling contract under
    every other call opcode.
    """
    callee = pre.deploy_contract(
        code=Op.MSTORE(offset=0, value=Op.CALLER)
        + callee_exit(offset=0, size=32)
    )
    target = pre.deploy_contract(
        code=Op.POP(call_opcode(address=callee))
        + Op.RETURNDATACOPY(dest_offset=0, offset=0, size=32)
        + Op.SSTORE(key=0, value=Op.MLOAD(offset=0))
        + Op.STOP,
        storage={0: PRESET_VALUE},
    )

    sender = pre.fund_eoa()
    tx = Transaction(sender=sender, to=target)

    expected_caller: Address | EOA
    if call_opcode == Op.DELEGATECALL:
        expected_caller = sender
    elif call_opcode in (Op.CALL, Op.CALLCODE, Op.STATICCALL):
        expected_caller = target
    else:
        raise ValueError(f"Unknown call opcode: {call_opcode}")

    post = {target: Account(storage={0: expected_caller})}

    state_test(pre=pre, post=post, tx=tx)
