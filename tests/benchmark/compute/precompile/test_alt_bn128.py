"""Benchmark ALT_BN128 precompile."""

import random

import pytest
from execution_testing import (
    Address,
    Alloc,
    BenchmarkTestFiller,
    Bytecode,
    Bytes,
    Conditional,
    Fork,
    JumpLoopGenerator,
    Op,
    OpcodeTarget,
    ReceiptStatusExpected,
    Transaction,
    WhileGas,
)
from py_ecc.optimized_bn128 import G1, G2, multiply, normalize

from tests.benchmark.helper.loops import looped_opcode_count
from tests.benchmark.helper.precompile import Precompile
from tests.byzantium.eip196_ec_add_mul.spec import PointG1, Scalar
from tests.byzantium.eip196_ec_add_mul.spec import Spec as EIP196Spec
from tests.byzantium.eip197_ec_pairing.spec import PointG2
from tests.byzantium.eip197_ec_pairing.spec import Spec as EIP197Spec


def _generate_bn128_pairs(n: int) -> Bytes:
    rng = random.Random(42)
    pairs = Bytes()
    for _ in range(n):
        x1, y1 = normalize(multiply(G1, rng.randint(1, 2**32 - 1)))
        x2, y2 = normalize(multiply(G2, rng.randint(1, 2**32 - 1)))
        g1 = PointG1(x1.n, y1.n)
        g2 = PointG2(
            (int(x2.coeffs[1]), int(x2.coeffs[0])),
            (int(y2.coeffs[1]), int(y2.coeffs[0])),
        )
        pairs = Bytes(pairs + g1 + g2)
    return pairs


def _scale_by_sender_balance(ret_offset: int) -> Bytecode:
    """
    Multiply the G1 point at memory 0 by the sender balance.

    All transactions of the block have the same sender, whose balance falls
    with each of them, so the result is different in every transaction.
    """
    return Op.MSTORE(64, Op.BALANCE(Op.ORIGIN)) + Op.POP(
        Op.STATICCALL(
            address=EIP196Spec.ECMUL,
            args_size=96,
            ret_offset=ret_offset,
            ret_size=64,
        )
    )


@pytest.mark.repricing
@pytest.mark.parametrize("num_pairs", [1, 24])
def test_ec_pairing(
    benchmark_test: BenchmarkTestFiller,
    pre: Alloc,
    fork: Fork,
    num_pairs: int,
) -> None:
    """Benchmark ecPairing with a different first G1 point in every call."""
    gas_costs = fork.gas_costs()

    # Memory: the G1 point Q, then the pairs. The scaled Q replaces the first
    # G1 point of the pairs.
    setup = Op.CALLDATACOPY(0, 0, Op.CALLDATASIZE) + _scale_by_sender_balance(
        ret_offset=64
    )
    add_q_to_first_point = Op.POP(
        Op.STATICCALL(
            address=EIP196Spec.ECADD,
            args_size=128,
            ret_offset=64,
            ret_size=64,
            # gas accounting
            address_warm=True,
            inner_call_cost=gas_costs.PRECOMPILE_ECADD,
        )
    )
    pairing = Conditional(
        condition=Op.STATICCALL(
            address=EIP197Spec.ECPAIRING,
            args_offset=64,
            args_size=192 * num_pairs,
            # gas accounting
            address_warm=True,
            inner_call_cost=gas_costs.PRECOMPILE_ECPAIRING_BASE
            + gas_costs.PRECOMPILE_ECPAIRING_PER_POINT * num_pairs,
        ),
        if_false=Op.REVERT(0, 0),
    )
    pairing_gas = pairing.gas_cost(fork)
    # The part of the gas a call cannot forward.
    extra_gas = fork.min_gas_for_call_forward(pairing_gas) - pairing_gas
    loop = WhileGas(
        body=add_q_to_first_point + pairing, fork=fork, extra_gas=extra_gas
    )
    # The last transaction can be too short for a single pairing.
    code = setup + Conditional(
        condition=Op.GT(Op.GAS, loop.gas_cost(fork) + extra_gas),
        if_true=loop,
    )

    benchmark_test(
        target_opcode=Precompile.BN128_PAIRING,
        tx=Transaction(
            to=pre.deploy_contract(code=code),
            sender=pre.fund_eoa(),
            data=EIP196Spec.Q1 + _generate_bn128_pairs(num_pairs),
        ),
        skip_gas_used_validation=True,
        verifications=[ReceiptStatusExpected()],
    )


@pytest.mark.repricing
@pytest.mark.parametrize(
    "precompile_address,operand,target",
    [
        pytest.param(
            EIP196Spec.ECADD, EIP196Spec.Q1, Precompile.BN128_ADD, id="ec_add"
        ),
        pytest.param(
            EIP196Spec.ECMUL,
            # Above the group order N, and 253 of 254 bits set modulo N.
            Scalar(EIP196Spec.N + 2**253 + 2**252 - 1),
            Precompile.BN128_MUL,
            id="ec_mul",
        ),
    ],
)
def test_alt_bn128_uncachable(
    benchmark_test: BenchmarkTestFiller,
    fork: Fork,
    gas_benchmark_value: int,
    precompile_address: Address,
    operand: PointG1 | Scalar,
    target: OpcodeTarget,
) -> None:
    """Benchmark ecAdd/ecMul with each output being the next input point."""
    gas_costs = fork.gas_costs()
    attack_block = Op.POP(
        Op.STATICCALL(
            address=precompile_address,
            args_offset=Op.PUSH0,
            args_size=Op.CALLDATASIZE,
            ret_offset=Op.PUSH0,
            ret_size=64,
            # gas accounting
            address_warm=True,
            inner_call_cost=gas_costs.PRECOMPILE_ECADD
            if precompile_address == EIP196Spec.ECADD
            else gas_costs.PRECOMPILE_ECMUL,
        )
    )

    benchmark_test(
        target_opcode=target,
        code_generator=JumpLoopGenerator(
            setup=Op.CALLDATACOPY(0, 0, 64)
            + _scale_by_sender_balance(ret_offset=0)
            + Op.CALLDATACOPY(64, 64, 64),
            attack_block=attack_block,
            tx_kwargs={"data": EIP196Spec.P1 + operand},
        ),
        expected_opcode_count=looped_opcode_count(
            Op.STATICCALL, attack_block, gas_benchmark_value, fork
        ),
    )
