"""
Test RETURNDATASIZE after a successful create.

Ported from:
state_tests/stReturnDataTest/returndatasize_following_successful_createFiller.json
state_tests/stReturnDataTest/call_then_create_successful_then_returndatasizeFiller.json
state_tests/stReturnDataTest/call_outsize_then_create_successful_then_returndatasizeFiller.json
state_tests/stReturnDataTest/create_callprecompile_returndatasizeFiller.json

@manually-enhanced: Do not overwrite. Four fillers parametrized by create
opcode, the call made before the create, and whether the initcode calls a
precompile. The buffer before the create and the RETURNDATASIZE the
initcode sees are now asserted too.
"""

import pytest
from execution_testing import (
    Account,
    Alloc,
    Bytecode,
    Hash,
    Initcode,
    Op,
    Opcodes,
    StateTestFiller,
    Transaction,
    compute_create_address,
)

REFERENCE_SPEC_GIT_PATH = "N/A"
REFERENCE_SPEC_VERSION = "N/A"

PRESET_VALUE = 0x60A7
# What the factory's call before the create returns.
CALL_BEFORE_RETURN_SIZE = 32
# What the initcode's own call returns; differs from the above, so the
# buffer each frame sees is told apart.
INITCODE_CALL_RETURN_SIZE = 16
IDENTITY_PRECOMPILE = 0x04
DEPLOYED_CODE = Hash(0x112233)


@pytest.mark.ported_from(
    [
        "state_tests/stReturnDataTest/returndatasize_following_successful_createFiller.json",  # noqa: E501
        "state_tests/stReturnDataTest/call_then_create_successful_then_returndatasizeFiller.json",  # noqa: E501
        "state_tests/stReturnDataTest/call_outsize_then_create_successful_then_returndatasizeFiller.json",  # noqa: E501
        "state_tests/stReturnDataTest/create_callprecompile_returndatasizeFiller.json",  # noqa: E501
    ],
)
@pytest.mark.valid_from("Byzantium")
@pytest.mark.with_all_create_opcodes
@pytest.mark.parametrize(
    "call_before",
    [
        pytest.param(None, id="no_call_before"),
        pytest.param(0, id="call_before_without_output"),
        pytest.param(CALL_BEFORE_RETURN_SIZE, id="call_before_with_output"),
    ],
)
@pytest.mark.parametrize(
    "initcode_calls", [False, True], ids=["initcode_returns", "initcode_calls"]
)
def test_returndatasize_after_create(
    state_test: StateTestFiller,
    pre: Alloc,
    create_opcode: Opcodes,
    call_before: int | None,
    initcode_calls: bool,
) -> None:
    """
    Store RETURNDATASIZE after a create whose initcode returns code.

    The code an initcode returns is deployed, not returned, so a successful
    create empties the buffer, whatever a call before it left there.
    """
    # The initcode records the size of the precompile's return data in the
    # created contract's storage before returning the code to deploy. The
    # identity precompile returns its input.
    initcode_prefix = (
        Op.POP(
            Op.CALL(
                address=IDENTITY_PRECOMPILE,
                args_size=INITCODE_CALL_RETURN_SIZE,
                ret_size=INITCODE_CALL_RETURN_SIZE,
            )
        )
        + Op.SSTORE(key=0, value=Op.RETURNDATASIZE)
        if initcode_calls
        else None
    )
    initcode = Initcode(
        deploy_code=DEPLOYED_CODE, initcode_prefix=initcode_prefix
    )

    returner = pre.deploy_contract(
        code=Op.RETURN(offset=0, size=CALL_BEFORE_RETURN_SIZE)
    )
    call = (
        Bytecode()
        if call_before is None
        else Op.POP(Op.CALL(address=returner, ret_size=call_before))
    )

    target_code = (
        call
        # The buffer the create starts with.
        + Op.SSTORE(key=1, value=Op.RETURNDATASIZE)
        + Op.CALLDATACOPY(dest_offset=0, offset=0, size=Op.CALLDATASIZE)
        + Op.POP(create_opcode(value=0, offset=0, size=Op.CALLDATASIZE))
        + Op.SSTORE(key=0, value=Op.RETURNDATASIZE)
        + Op.STOP
    )
    target = pre.deploy_contract(
        code=target_code, storage={0: PRESET_VALUE, 1: PRESET_VALUE}
    )

    tx = Transaction(sender=pre.fund_eoa(), to=target, data=initcode)

    created = compute_create_address(
        address=target, nonce=1, initcode=initcode, opcode=create_opcode
    )
    post = {
        target: Account(
            storage={
                0: 0,
                1: 0 if call_before is None else CALL_BEFORE_RETURN_SIZE,
            }
        ),
        created: Account(
            code=DEPLOYED_CODE,
            storage={0: INITCODE_CALL_RETURN_SIZE} if initcode_calls else {},
        ),
    }

    state_test(pre=pre, post=post, tx=tx)
