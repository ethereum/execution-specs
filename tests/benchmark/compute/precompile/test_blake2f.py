"""Benchmark BLAKE2F precompile."""

import pytest
from execution_testing import (
    BenchmarkTestFiller,
    Bytecode,
    Fork,
    JumpLoopGenerator,
    Op,
)

from tests.benchmark.helper.loops import looped_opcode_count
from tests.benchmark.helper.precompile import Precompile
from tests.istanbul.eip152_blake2.common import Blake2bInput
from tests.istanbul.eip152_blake2.spec import Spec as Blake2bSpec


@pytest.mark.repricing
@pytest.mark.parametrize("num_rounds", [1, 4096])
def test_blake2f_uncachable(
    benchmark_test: BenchmarkTestFiller,
    fork: Fork,
    gas_benchmark_value: int,
    num_rounds: int,
) -> None:
    """
    Benchmark BLAKE2F with the final block flag flipped in every call.

    Two inputs, with and without the flag, take turns. Each output is the
    state of the other input.
    """
    gas_costs = fork.gas_costs()
    final = bytes(Blake2bInput(rounds=num_rounds, f=True))
    not_final = bytes(Blake2bInput(rounds=num_rounds, f=False))
    size = len(final)
    state_offset = Blake2bSpec.BLAKE2_PRECOMPILE_ROUNDS_LENGTH

    def compress(input_offset: int, next_input_offset: int) -> Bytecode:
        return Op.POP(
            Op.STATICCALL(
                address=Blake2bSpec.BLAKE2_PRECOMPILE_ADDRESS,
                args_offset=input_offset,
                args_size=size,
                ret_offset=next_input_offset + state_offset,
                ret_size=Blake2bSpec.BLAKE2B_PRECOMPILE_H_LENGTH,
                # gas accounting
                address_warm=True,
                inner_call_cost=gas_costs.PRECOMPILE_BLAKE2F_BASE
                + gas_costs.PRECOMPILE_BLAKE2F_PER_ROUND * num_rounds,
            )
        )

    attack_block = compress(0, size) + compress(size, 0)

    benchmark_test(
        target_opcode=Precompile.BLAKE2F,
        code_generator=JumpLoopGenerator(
            # The sender balance makes the inputs different in every
            # transaction.
            setup=Op.CALLDATACOPY(0, 0, Op.CALLDATASIZE)
            + Op.MSTORE(state_offset, Op.BALANCE(Op.ORIGIN)),
            attack_block=attack_block,
            tx_kwargs={"data": final + not_final},
        ),
        expected_opcode_count=looped_opcode_count(
            Op.STATICCALL, attack_block, gas_benchmark_value, fork
        ),
    )
