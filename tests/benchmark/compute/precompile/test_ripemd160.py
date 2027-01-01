"""Benchmark RIPEMD-160 precompile."""

import pytest
from execution_testing import BenchmarkTestFiller, Fork, JumpLoopGenerator, Op

from tests.benchmark.helper.loops import looped_opcode_count
from tests.benchmark.helper.precompile import Precompile
from tests.frontier.precompiles.spec import Spec as PrecompilesSpec


@pytest.mark.repricing
# 64 is the hash block size, where the padding takes a whole extra block.
@pytest.mark.parametrize("size", [64, 4096])
def test_ripemd160_uncachable(
    benchmark_test: BenchmarkTestFiller,
    fork: Fork,
    gas_benchmark_value: int,
    size: int,
) -> None:
    """Benchmark RIPEMD-160 with each digest being a part of the next input."""
    gas_costs = fork.gas_costs()
    attack_block = Op.POP(
        Op.STATICCALL(
            address=PrecompilesSpec.RIPEMD160,
            args_offset=Op.PUSH0,
            args_size=size,
            ret_offset=Op.PUSH0,
            ret_size=32,
            # gas accounting
            address_warm=True,
            inner_call_cost=gas_costs.PRECOMPILE_RIPEMD160_BASE
            + size // 32 * gas_costs.PRECOMPILE_RIPEMD160_PER_WORD,
        )
    )

    benchmark_test(
        target_opcode=Precompile.RIPEMD160,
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
