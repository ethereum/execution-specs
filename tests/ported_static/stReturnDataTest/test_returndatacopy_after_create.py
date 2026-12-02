"""
Test RETURNDATACOPY after a create whose initcode stops, returns or reverts.

Ported from:
state_tests/stReturnDataTest/returndatacopy_following_createFiller.json
state_tests/stReturnDataTest/returndatacopy_following_successful_createFiller.json
state_tests/stReturnDataTest/returndatacopy_0_0_following_successful_createFiller.json
state_tests/stReturnDataTest/returndatacopy_following_revert_in_createFiller.json
state_tests/stReturnDataTest/returndatacopy_afterFailing_createFiller.json

@manually-enhanced: Do not overwrite. Five fillers parametrized by create
opcode, how the initcode exits and the copied range, with the outcome and
the created account derived from them.
"""

import pytest
from execution_testing import (
    Account,
    Alloc,
    Hash,
    Op,
    Opcodes,
    StateTestFiller,
    Transaction,
    compute_create_address,
)

REFERENCE_SPEC_GIT_PATH = "N/A"
REFERENCE_SPEC_VERSION = "N/A"

PRESET_VALUE = 0x60A7
MEMORY_WORD = 0x112233445566778899AABBCCDDEEFF
INITCODE_OUTPUT = (
    0x111122223333444455556666777788889999AAAABBBBCCCCDDDDEEEEFFFF
)
# A returning initcode deploys this much of INITCODE_OUTPUT as code; a
# reverting one returns a different amount of it as data, so the two are
# told apart.
DEPLOYED_CODE_SIZE = 32
REVERT_DATA_SIZE = 16


@pytest.mark.ported_from(
    [
        "state_tests/stReturnDataTest/returndatacopy_following_createFiller.json",  # noqa: E501
        "state_tests/stReturnDataTest/returndatacopy_following_successful_createFiller.json",  # noqa: E501
        "state_tests/stReturnDataTest/returndatacopy_0_0_following_successful_createFiller.json",  # noqa: E501
        "state_tests/stReturnDataTest/returndatacopy_following_revert_in_createFiller.json",  # noqa: E501
        "state_tests/stReturnDataTest/returndatacopy_afterFailing_createFiller.json",  # noqa: E501
    ],
)
@pytest.mark.valid_from("Byzantium")
@pytest.mark.with_all_create_opcodes
@pytest.mark.parametrize("initcode_exit", ["stop", "return", "revert"])
@pytest.mark.parametrize(
    "offset, size",
    [
        pytest.param(0, 0, id="copy_nothing"),
        pytest.param(0, REVERT_DATA_SIZE, id="copy_revert_data_size"),
        pytest.param(
            1, REVERT_DATA_SIZE, id="copy_revert_data_size_at_offset_1"
        ),
    ],
)
def test_returndatacopy_after_create(
    state_test: StateTestFiller,
    pre: Alloc,
    create_opcode: Opcodes,
    initcode_exit: str,
    offset: int,
    size: int,
) -> None:
    """
    Copy return data after a create, then store the copied word.

    Only a reverting initcode leaves its output in the return data buffer;
    the code a successful initcode returns is deployed instead. A copy past
    the end of the buffer halts the frame, reverting the create, and the
    pre-set storage values survive.
    """
    # Marks that the initcode ran, in the created account's storage.
    initcode_body = Op.SSTORE(key=0, value=1) + Op.MSTORE(
        offset=0, value=INITCODE_OUTPUT
    )
    if initcode_exit == "stop":
        initcode = initcode_body + Op.STOP
        deployed_code = b""
        return_data = b""
    elif initcode_exit == "return":
        initcode = initcode_body + Op.RETURN(offset=0, size=DEPLOYED_CODE_SIZE)
        deployed_code = bytes(Hash(INITCODE_OUTPUT))[:DEPLOYED_CODE_SIZE]
        return_data = b""
    elif initcode_exit == "revert":
        initcode = initcode_body + Op.REVERT(offset=0, size=REVERT_DATA_SIZE)
        deployed_code = b""
        return_data = bytes(Hash(INITCODE_OUTPUT))[:REVERT_DATA_SIZE]
    else:
        raise ValueError(f"Unknown initcode exit: {initcode_exit}")

    target = pre.deploy_contract(
        code=Op.CALLDATACOPY(dest_offset=0, offset=0, size=Op.CALLDATASIZE)
        + Op.POP(create_opcode(value=0, offset=0, size=Op.CALLDATASIZE))
        + Op.SSTORE(key=0, value=Op.RETURNDATASIZE)
        + Op.MSTORE(offset=0, value=MEMORY_WORD)
        + Op.RETURNDATACOPY(dest_offset=0, offset=offset, size=size)
        + Op.SSTORE(key=1, value=Op.MLOAD(offset=0))
        + Op.STOP,
        storage={0: PRESET_VALUE, 1: PRESET_VALUE},
    )

    tx = Transaction(sender=pre.fund_eoa(), to=target, data=initcode)

    created = compute_create_address(
        address=target, nonce=1, initcode=initcode, opcode=create_opcode
    )
    if offset + size <= len(return_data):
        memory = bytearray(Hash(MEMORY_WORD))
        memory[:size] = return_data[offset : offset + size]
        post = {
            target: Account(
                storage={0: len(return_data), 1: int.from_bytes(memory)}
            ),
            created: Account.NONEXISTENT
            if initcode_exit == "revert"
            else Account(nonce=1, code=deployed_code, storage={0: 1}),
        }
    else:
        # The halted frame reverts the create along with everything else.
        post = {
            target: Account(storage={0: PRESET_VALUE, 1: PRESET_VALUE}),
            created: Account.NONEXISTENT,
        }

    state_test(pre=pre, post=post, tx=tx)
