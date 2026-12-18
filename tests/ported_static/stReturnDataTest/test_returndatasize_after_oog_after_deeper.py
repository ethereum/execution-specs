"""
Test the return data after a callee whose own sub-call returned data fails.

Ported from:
state_tests/stReturnDataTest/returndatasize_after_oog_after_deeperFiller.json

@manually-enhanced: Do not overwrite. The hand-built out-of-gas loop is
Om.OOG, the hardcoded call gas is dropped, and the caller's buffer and
memory are pre-set so the expected empty buffer and untouched memory are
observable.
"""

import pytest
from execution_testing import (
    Account,
    Alloc,
    Bytecode,
    Op,
    StateTestFiller,
    Transaction,
)
from execution_testing import Macros as Om

REFERENCE_SPEC_GIT_PATH = "N/A"
REFERENCE_SPEC_VERSION = "N/A"

PRESET_VALUE = 0xFFFFFFFF
MEMORY_WORD = 0x112233445566778899AABBCCDDEEFF


@pytest.mark.ported_from(
    [
        "state_tests/stReturnDataTest/returndatasize_after_oog_after_deeperFiller.json"  # noqa: E501
    ],
)
@pytest.mark.valid_from("Byzantium")
def test_returndatasize_after_oog_after_deeper(
    state_test: StateTestFiller,
    pre: Alloc,
    prefill_buffer_call: Bytecode,
) -> None:
    """
    Call a contract that receives return data and then runs out of gas.

    The data its own sub-call returned dies with the failed frame: the
    caller sees a failed call, an empty buffer and unwritten output memory.
    """
    deepest = pre.deploy_contract(
        code=Op.MSTORE(offset=0, value=0xFF) + Op.RETURN(offset=0, size=32)
    )
    failing = pre.deploy_contract(
        code=Op.POP(Op.CALL(address=deepest)) + Om.OOG
    )
    target = pre.deploy_contract(
        # Fill the buffer, so an untouched stale buffer would show.
        code=prefill_buffer_call
        + Op.MSTORE(offset=0, value=MEMORY_WORD)
        + Op.SSTORE(key=2, value=Op.CALL(address=failing, ret_size=32))
        + Op.SSTORE(key=0, value=Op.RETURNDATASIZE)
        + Op.SSTORE(key=1, value=Op.MLOAD(offset=0))
        + Op.STOP,
        storage={0: PRESET_VALUE, 1: PRESET_VALUE, 2: PRESET_VALUE},
    )

    tx = Transaction(sender=pre.fund_eoa(), to=target)

    post = {target: Account(storage={0: 0, 1: MEMORY_WORD, 2: 0})}

    state_test(pre=pre, post=post, tx=tx)
