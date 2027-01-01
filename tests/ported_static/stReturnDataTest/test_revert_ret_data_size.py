"""
Test that a failing call or create after a successful call empties the buffer.

The original test was written by Ori Pomerantz (qbzzt1@gmail.com).

Ported from:
state_tests/stReturnDataTest/revertRetDataSizeFiller.yml

@manually-enhanced: Do not overwrite. Per-case code replaces the calldata
dispatcher; the jump and CREATE2 init codes fail as the filler intended.
Split into a call and a create test over all opcodes of each, valid from
Byzantium (RETURNDATASIZE), and the hardcoded gas limit is dropped.
"""

import pytest
from execution_testing import (
    Account,
    Address,
    Alloc,
    Op,
    Opcode,
    Opcodes,
    StateTestFiller,
    Transaction,
    compute_create_address,
)

REFERENCE_SPEC_GIT_PATH = "N/A"
REFERENCE_SPEC_VERSION = "N/A"

FAILING_CODE = {
    "out_of_gas": Op.SHA3(offset=0x0, size=Op.SUB(0x0, 0x1)) + Op.STOP,
    "stack_underflow": Op.POP + Op.STOP,
    "bad_jump": Op.JUMP(pc=0x0),
    "bad_jumpi": Op.JUMPI(pc=0x1, condition=0x1),
    "invalid_opcode": Op.INVALID + Op.STOP,
}
RETURNED_SIZE = 0x40
CANARY = 0x60A7

pytestmark = [
    pytest.mark.ported_from(
        ["state_tests/stReturnDataTest/revertRetDataSizeFiller.yml"],
    ),
    pytest.mark.valid_from("Byzantium"),
    pytest.mark.parametrize(
        "failure",
        [
            "out_of_gas",
            "stack_underflow",
            "bad_jump",
            "bad_jumpi",
            "invalid_opcode",
            "nonexistent_account",
        ],
    ),
]


@pytest.mark.with_all_call_opcodes
def test_revert_ret_data_size_after_call(
    state_test: StateTestFiller,
    pre: Alloc,
    call_opcode: Opcode,
    failure: str,
) -> None:
    """
    Make a call that returns data, then a failing call with the same opcode.

    Every `failure` makes the second call fail and empty the buffer, except
    `nonexistent_account`, where it succeeds and returns nothing.
    """
    returner = pre.deploy_contract(
        code=Op.MSTORE(offset=0x0, value=Op.DIV(Op.SUB(0x0, 0x1), 0x2))
        + Op.MSTORE(offset=0x20, value=Op.ADD(Op.MLOAD(offset=0x0), 0x1))
        + Op.RETURN(offset=0x0, size=RETURNED_SIZE),
    )
    if failure == "out_of_gas":
        failing_call = call_opcode(
            gas=0, address=returner, ret_size=RETURNED_SIZE
        )
    elif failure == "nonexistent_account":
        failing_call = call_opcode(
            address=pre.nonexistent_account(), ret_size=RETURNED_SIZE
        )
    else:
        failing_call = call_opcode(
            address=pre.deploy_contract(code=FAILING_CODE[failure]),
            ret_size=RETURNED_SIZE,
        )

    # Slot 0: the size after the first call; slot 3: the second call's
    # result; slot 1: the size after it; slot 2: a canary.
    target = pre.deploy_contract(
        code=Op.POP(call_opcode(address=returner, ret_size=RETURNED_SIZE))
        + Op.SSTORE(key=0x0, value=Op.RETURNDATASIZE)
        + Op.SSTORE(key=0x3, value=failing_call)
        + Op.SSTORE(key=0x1, value=Op.RETURNDATASIZE)
        + Op.SSTORE(key=0x2, value=CANARY)
        + Op.STOP,
        storage={0: CANARY, 1: CANARY, 3: CANARY},
    )

    tx = Transaction(sender=pre.fund_eoa(), to=target)

    result = 1 if failure == "nonexistent_account" else 0
    post = {
        target: Account(storage={0: RETURNED_SIZE, 1: 0, 2: CANARY, 3: result})
    }

    state_test(pre=pre, post=post, tx=tx)


@pytest.mark.with_all_create_opcodes
def test_revert_ret_data_size_after_create(
    state_test: StateTestFiller,
    pre: Alloc,
    create_opcode: Opcodes,
    failure: str,
) -> None:
    """
    Make a call that returns data, then a create whose initcode fails.

    Every `failure` makes the create fail and empty the buffer, except
    `nonexistent_account`, where the initcode stops and deploys an empty
    contract.
    """
    if failure == "nonexistent_account":
        initcode = bytes(Op.STOP)
    else:
        initcode = bytes(FAILING_CODE[failure])

    returner = pre.deploy_contract(
        code=Op.MSTORE(offset=0x0, value=Op.DIV(Op.SUB(0x0, 0x1), 0x2))
        + Op.MSTORE(offset=0x20, value=Op.ADD(Op.MLOAD(offset=0x0), 0x1))
        + Op.RETURN(offset=0x0, size=RETURNED_SIZE),
    )
    # Slot 0: the size after the call; slot 3: the create's result; slot 1:
    # the size after it; slot 2: a canary.
    target = pre.deploy_contract(
        code=Op.POP(Op.STATICCALL(address=returner, ret_size=RETURNED_SIZE))
        + Op.SSTORE(key=0x0, value=Op.RETURNDATASIZE)
        + Op.MSTORE(
            offset=0x0,
            value=Op.PUSH32[int.from_bytes(initcode.ljust(32, b"\0"), "big")],
        )
        + Op.SSTORE(
            key=0x3,
            value=create_opcode(value=0, offset=0x0, size=len(initcode)),
        )
        + Op.SSTORE(key=0x1, value=Op.RETURNDATASIZE)
        + Op.SSTORE(key=0x2, value=CANARY)
        + Op.STOP,
        storage={0: CANARY, 1: CANARY, 3: CANARY},
    )

    tx = Transaction(sender=pre.fund_eoa(), to=target)

    created = compute_create_address(
        address=target, nonce=1, initcode=initcode, opcode=create_opcode
    )
    post: dict[Address, Account | None]
    if failure == "nonexistent_account":
        result = int.from_bytes(created, "big")
        post = {created: Account(nonce=1, code=b"")}
    else:
        result = 0
        post = {created: Account.NONEXISTENT}
    post[target] = Account(
        storage={0: RETURNED_SIZE, 1: 0, 2: CANARY, 3: result}
    )

    state_test(pre=pre, post=post, tx=tx)
