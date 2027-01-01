"""
Test that return data an intermediate frame received does not leak upward.

The original test was written by Ori Pomerantz (qbzzt1@gmail.com).

Ported from:
state_tests/stReturnDataTest/clearReturnBufferFiller.yml

@manually-enhanced: Do not overwrite. The Yul dispatcher and its 168
indexed cases are two tests parametrized by opcode, intermediate outcome,
how the innermost frame exits and the buffer size. The filler's 0xF3FD
buffer source named an account that does not exist, and its STATICCALL
intermediate wrote storage, so it always failed; both are fixed.
"""

import pytest
from execution_testing import (
    Account,
    Address,
    Alloc,
    Bytecode,
    Op,
    Opcode,
    Opcodes,
    StateTestFiller,
    Transaction,
    compute_create_address,
)

REFERENCE_SPEC_GIT_PATH = "N/A"
REFERENCE_SPEC_VERSION = "N/A"

PRESET_VALUE = 0x60A7
# Where an intermediate frame records the buffer it received.
WITNESS_SLOT = 0x10

BUFFER_SIZES = [0x01, 0x10, 0x20, 0xFF, 0x100, 0xFFF, 0x1000]

pytestmark = [
    pytest.mark.ported_from(
        ["state_tests/stReturnDataTest/clearReturnBufferFiller.yml"],
    ),
    pytest.mark.valid_from("Byzantium"),
    pytest.mark.parametrize("buffer_size", BUFFER_SIZES),
    pytest.mark.parametrize(
        "innermost_exit",
        [
            pytest.param(Op.RETURN, id="return"),
            pytest.param(Op.REVERT, id="revert"),
        ],
    ),
    pytest.mark.parametrize(
        "intermediate_fails",
        [False, True],
        ids=["intermediate_succeeds", "intermediate_fails"],
    ),
]


def intermediate_code(
    pre: Alloc,
    innermost_exit: Opcode,
    buffer_size: int,
    record: bool,
    fails: bool,
) -> Bytecode:
    """
    Return code that receives a buffer from a call and does not pass it on.

    It stops without output, or fails with INVALID; when `record` is set it
    first stores the size of the buffer it received.
    """
    innermost = pre.deploy_contract(
        code=Op.MSTORE(offset=0, value=PRESET_VALUE)
        + innermost_exit(offset=0, size=buffer_size)
    )
    code = Op.POP(Op.CALL(address=innermost))
    if record:
        code += Op.SSTORE(key=WITNESS_SLOT, value=Op.RETURNDATASIZE)
    return code + (Op.INVALID if fails else Op.STOP)


@pytest.mark.with_all_call_opcodes
def test_clear_return_buffer_after_call(
    state_test: StateTestFiller,
    pre: Alloc,
    call_opcode: Opcode,
    intermediate_fails: bool,
    innermost_exit: Opcode,
    buffer_size: int,
) -> None:
    """
    Call an intermediate contract that receives a buffer and drops it.

    The caller's buffer only ever holds what the intermediate itself
    returned, which is nothing.
    """
    # A STATICCALL intermediate cannot write its record.
    record = call_opcode != Op.STATICCALL
    intermediate = pre.deploy_contract(
        code=intermediate_code(
            pre, innermost_exit, buffer_size, record, intermediate_fails
        )
    )
    target = pre.deploy_contract(
        code=Op.POP(call_opcode(address=intermediate))
        + Op.SSTORE(key=0, value=Op.RETURNDATASIZE)
        + Op.STOP,
        storage={0: PRESET_VALUE},
    )

    tx = Transaction(sender=pre.fund_eoa(), to=target)

    target_storage = {0: 0}
    intermediate_storage: dict[int, int] = {}
    if record and not intermediate_fails:
        # CALLCODE and DELEGATECALL run the intermediate in the target.
        if call_opcode == Op.CALL:
            intermediate_storage[WITNESS_SLOT] = buffer_size
        else:
            target_storage[WITNESS_SLOT] = buffer_size
    post: dict[Address, Account] = {
        target: Account(storage=target_storage),
        intermediate: Account(storage=intermediate_storage),
    }

    state_test(pre=pre, post=post, tx=tx)


@pytest.mark.with_all_create_opcodes
def test_clear_return_buffer_after_create(
    state_test: StateTestFiller,
    pre: Alloc,
    create_opcode: Opcodes,
    intermediate_fails: bool,
    innermost_exit: Opcode,
    buffer_size: int,
) -> None:
    """
    Create a contract whose initcode receives a buffer and drops it.

    The initcode deploys no code and returns nothing, so the creator's
    buffer stays empty.
    """
    initcode = intermediate_code(
        pre, innermost_exit, buffer_size, True, intermediate_fails
    )
    target = pre.deploy_contract(
        code=Op.CALLDATACOPY(dest_offset=0, offset=0, size=Op.CALLDATASIZE)
        + Op.POP(create_opcode(value=0, offset=0, size=Op.CALLDATASIZE))
        + Op.SSTORE(key=0, value=Op.RETURNDATASIZE)
        + Op.STOP,
        storage={0: PRESET_VALUE},
    )

    tx = Transaction(sender=pre.fund_eoa(), to=target, data=initcode)

    created = compute_create_address(
        address=target, nonce=1, initcode=initcode, opcode=create_opcode
    )
    post = {
        target: Account(storage={0: 0}),
        created: Account.NONEXISTENT
        if intermediate_fails
        else Account(nonce=1, code=b"", storage={WITNESS_SLOT: buffer_size}),
    }

    state_test(pre=pre, post=post, tx=tx)
