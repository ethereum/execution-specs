"""
Test the return data buffer before any call or create has run.

Ported from:
state_tests/stReturnDataTest/returndatasize_initialFiller.json
state_tests/stReturnDataTest/returndatasize_initial_zero_readFiller.json
state_tests/stReturnDataTest/returndatacopy_initialFiller.json
state_tests/stReturnDataTest/returndatacopy_initial_big_sumFiller.json
state_tests/stReturnDataTest/returndatacopy_initial_256Filler.json

@manually-enhanced: Do not overwrite. Five fillers merged into a size test
and a copy test parametrized on the copied range. The zero-length copy now
stores a pre-set memory word, and the unused calldata variants are dropped.
"""

import pytest
from execution_testing import (
    Account,
    Alloc,
    Op,
    StateTestFiller,
    Transaction,
)

REFERENCE_SPEC_GIT_PATH = "N/A"
REFERENCE_SPEC_VERSION = "N/A"

pytestmark = pytest.mark.valid_from("Byzantium")

PRESET_VALUE = 0x60A7
MEMORY_WORD = 0x112233445566778899AABBCCDDEEFF


@pytest.mark.ported_from(
    ["state_tests/stReturnDataTest/returndatasize_initialFiller.json"],
)
def test_returndatasize_initial(
    state_test: StateTestFiller,
    pre: Alloc,
) -> None:
    """Store RETURNDATASIZE before any call: the buffer starts empty."""
    target = pre.deploy_contract(
        code=Op.SSTORE(key=0, value=Op.RETURNDATASIZE) + Op.STOP,
        storage={0: PRESET_VALUE},
    )

    tx = Transaction(sender=pre.fund_eoa(), to=target)

    post = {target: Account(storage={0: 0})}

    state_test(pre=pre, post=post, tx=tx)


@pytest.mark.ported_from(
    [
        "state_tests/stReturnDataTest/returndatasize_initial_zero_readFiller.json",  # noqa: E501
        "state_tests/stReturnDataTest/returndatacopy_initialFiller.json",
        "state_tests/stReturnDataTest/returndatacopy_initial_big_sumFiller.json",  # noqa: E501
        "state_tests/stReturnDataTest/returndatacopy_initial_256Filler.json",
    ],
)
@pytest.mark.parametrize(
    "dest_offset, offset, size",
    [
        pytest.param(0, 0, 0, id="nothing"),
        pytest.param(0, 0, 32, id="word"),
        # offset + size overflows 64 bits.
        pytest.param(0, 2**63, 2**63, id="range_overflowing_64_bits"),
        # The memory range ends just before, at, or just past 2**256.
        pytest.param(2**256 - 0x65, 0, 0x64, id="dest_ending_before_2_256"),
        pytest.param(2**256 - 0x64, 0, 0x64, id="dest_ending_at_2_256"),
        pytest.param(2**256 - 0x63, 0, 0x64, id="dest_ending_past_2_256"),
    ],
)
def test_returndatacopy_initial(
    state_test: StateTestFiller,
    pre: Alloc,
    dest_offset: int,
    offset: int,
    size: int,
) -> None:
    """
    Copy from the return data buffer before any call.

    The buffer starts empty, so only a zero-length copy succeeds, leaving
    memory unchanged; any other copy halts the frame and the pre-set
    storage value survives.
    """
    target = pre.deploy_contract(
        code=Op.MSTORE(offset=0, value=MEMORY_WORD)
        + Op.RETURNDATACOPY(dest_offset=dest_offset, offset=offset, size=size)
        + Op.SSTORE(key=0, value=Op.MLOAD(offset=0))
        + Op.STOP,
        storage={0: PRESET_VALUE},
    )

    tx = Transaction(sender=pre.fund_eoa(), to=target)

    expected = MEMORY_WORD if size == 0 else PRESET_VALUE
    post = {target: Account(storage={0: expected})}

    state_test(pre=pre, post=post, tx=tx)
