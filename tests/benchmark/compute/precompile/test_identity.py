"""Benchmark IDENTITY precompile."""

import pytest
from execution_testing import BenchmarkTestFiller, Fork, JumpLoopGenerator, Op

from tests.benchmark.helper.loops import looped_opcode_count
from tests.benchmark.helper.precompile import Precompile
from tests.frontier.identity_precompile.spec import Spec as IdentitySpec


@pytest.mark.repricing
@pytest.mark.parametrize("size", [32, 16 * 1024])
def test_identity_uncachable(
    benchmark_test: BenchmarkTestFiller,
    fork: Fork,
    gas_benchmark_value: int,
    size: int,
) -> None:
    """
    Benchmark IDENTITY with a different input in every call.

    The whole output is copied back to memory.
    """
    gas_costs = fork.gas_costs()
    # Add the call's result, 1, to the first word of the input.
    attack_block = Op.MSTORE(
        0,
        Op.ADD(
            Op.MLOAD(0),
            Op.STATICCALL(
                address=IdentitySpec.IDENTITY,
                args_offset=Op.PUSH0,
                args_size=size,
                ret_offset=Op.PUSH0,
                ret_size=size,
                # gas accounting
                address_warm=True,
                inner_call_cost=gas_costs.PRECOMPILE_IDENTITY_BASE
                + size // 32 * gas_costs.PRECOMPILE_IDENTITY_PER_WORD,
            ),
        ),
    )

    benchmark_test(
        target_opcode=Precompile.IDENTITY,
        code_generator=JumpLoopGenerator(
            # The sender balance makes the inputs different in every
            # transaction.
            setup=Op.MSTORE(0, Op.BALANCE(Op.ORIGIN)),
            attack_block=attack_block,
        ),
        expected_opcode_count=looped_opcode_count(
            Op.STATICCALL, attack_block, gas_benchmark_value, fork
        ),
    )
