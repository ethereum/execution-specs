"""Test the payload attributes the chain builder sends for the next block."""

from typing import Any, Dict

import pytest

from execution_testing.forks import Amsterdam

from ..rpc.chain_builder_eth_rpc import ChainBuilderEthRPC


def chain_builder() -> ChainBuilderEthRPC:
    """
    Return a chain builder on Amsterdam without connecting to a client.

    `__init__` sends the initial forkchoice update, which the payload
    attribute logic does not need.
    """
    builder = ChainBuilderEthRPC.__new__(ChainBuilderEthRPC)
    builder.fork = Amsterdam
    return builder


def head(number: int, **fields: Any) -> Dict[str, Any]:
    """Return a head block with the fields the payload attributes read."""
    return {
        "number": hex(number),
        "timestamp": hex(number * 12),
        "gasLimit": hex(60_000_000),
        **fields,
    }


@pytest.mark.parametrize(
    "head_block,expected_slot_number",
    [
        pytest.param(
            head(0),
            1,
            id="genesis_written_before_the_slot_number_fork",
        ),
        pytest.param(
            head(0, slotNumber="0x0"),
            1,
            id="genesis_with_slot_number",
        ),
        pytest.param(
            head(7, slotNumber="0x9"),
            10,
            id="later_head_with_slot_number",
        ),
    ],
)
def test_next_slot_number(
    head_block: Dict[str, Any], expected_slot_number: int
) -> None:
    """The next block's slot number follows the head's."""
    attributes = chain_builder()._payload_attributes(head_block)
    assert attributes.slot_number == expected_slot_number


def test_later_head_without_slot_number_fails() -> None:
    """Only block 0 may lack a slot number once the fork requires one."""
    with pytest.raises(AssertionError, match="slot number"):
        chain_builder()._payload_attributes(head(7))
