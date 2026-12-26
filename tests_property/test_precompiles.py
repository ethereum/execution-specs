"""
The precompiled contracts a fork has, against the framework.

The framework lists each fork's precompile addresses apart from `src/`.
What a precompile charges and computes has no property here.
"""

from execution_testing.forks import Fork

from ethereum.state import Address
from ethereum_spec_tools.forks import Hardfork


def test_precompile_addresses_match_the_framework(
    fork: Fork, spec: Hardfork
) -> None:
    """A fork has a precompile at exactly the addresses the framework lists."""
    mapping = spec.module("vm.precompiled_contracts.mapping")
    expected = {Address(precompile) for precompile in fork.precompiles()}
    assert set(mapping.PRE_COMPILED_CONTRACTS) == expected
