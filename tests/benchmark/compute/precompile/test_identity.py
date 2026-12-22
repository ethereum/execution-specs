"""Benchmark IDENTITY precompile."""

import pytest
from execution_testing import BenchmarkTestFiller, JumpLoopGenerator, Op

from tests.benchmark.helper.precompile import Precompile
from tests.frontier.identity_precompile.spec import Spec as IdentitySpec


@pytest.mark.repricing
@pytest.mark.parametrize("size", [32, 16 * 1024])
def test_identity_fixed_size(
    benchmark_test: BenchmarkTestFiller, size: int
) -> None:
    """Benchmark IDENTITY with the whole output copied back to memory."""
    benchmark_test(
        target_opcode=Precompile.IDENTITY,
        code_generator=JumpLoopGenerator(
            setup=Op.CODECOPY(0, 0, size),
            attack_block=Op.POP(
                Op.STATICCALL(
                    address=IdentitySpec.IDENTITY,
                    args_offset=Op.PUSH0,
                    args_size=size,
                    ret_offset=Op.PUSH0,
                    ret_size=size,
                )
            ),
        ),
    )
