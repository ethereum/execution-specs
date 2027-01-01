"""Benchmark BLS12_381 precompile."""

import random
from collections.abc import Callable
from functools import cache

import pytest
from execution_testing import (
    Alloc,
    BenchmarkTestFiller,
    Block,
    Bytecode,
    Bytes,
    Fork,
    Hash,
    IteratingBytecode,
    JumpLoopGenerator,
    Op,
    OpcodeTarget,
    TestPhaseManager,
    While,
)
from py_ecc import optimized_bls12_381 as bls_curve

from tests.benchmark.helper.loops import (
    DECREMENT_COUNTER_CONDITION,
    looped_opcode_count,
)
from tests.benchmark.helper.precompile import Precompile
from tests.prague.eip2537_bls_12_381_precompiles import spec as bls12381_spec
from tests.prague.eip2537_bls_12_381_precompiles.spec import (
    build_gas_calculation_function_map,
)

G1_SIZE = len(bls12381_spec.PointG1())
G2_SIZE = len(bls12381_spec.PointG2())


def _load_input_from_code(pre: Alloc, fork: Fork, data: Bytes) -> Bytecode:
    """
    Return setup code that copies `data` into memory at offset zero.

    The input is stored as the code of one or more max-size contracts and
    fetched with `EXTCODECOPY`, so the benchmark transaction carries no
    calldata. A large MSM input sent as calldata owes its data floor cost on
    every transaction the benchmark is split into, and the short remainder
    transaction of that split can fall below the floor.
    """
    chunk = fork.max_code_size()
    setup = Bytecode()
    for offset in range(0, len(data), chunk):
        piece = data[offset : offset + chunk]
        source = pre.deploy_contract(code=piece)
        setup += Op.EXTCODECOPY(
            address=source,
            dest_offset=offset,
            offset=0,
            size=len(piece),
            address_warm=False,
            data_size=len(piece),
            old_memory_size=offset,
            new_memory_size=offset + len(piece),
        )
    return setup


@cache
def _generate_bls12_g1_point(seed: int) -> Bytes:
    """Generate a valid BLS12-381 G1 point from a seed."""
    rng = random.Random(seed)
    k = rng.randint(1, 2**32 - 1)
    point = bls_curve.normalize(bls_curve.multiply(bls_curve.G1, k))
    x = int(point[0])
    y = int(point[1])
    return Bytes(x.to_bytes(64, "big") + y.to_bytes(64, "big"))


@cache
def _generate_bls12_g2_point(seed: int) -> Bytes:
    """Generate a valid BLS12-381 G2 point from a seed."""
    rng = random.Random(seed)
    k = rng.randint(1, 2**32 - 1)
    point = bls_curve.normalize(bls_curve.multiply(bls_curve.G2, k))
    x_im = int(point[0].coeffs[0])
    x_re = int(point[0].coeffs[1])
    y_im = int(point[1].coeffs[0])
    y_re = int(point[1].coeffs[1])
    return Bytes(
        x_im.to_bytes(64, "big")
        + x_re.to_bytes(64, "big")
        + y_im.to_bytes(64, "big")
        + y_re.to_bytes(64, "big")
    )


def _msm_worstcase_input(
    k: int, generate_point: Callable[[int], Bytes]
) -> Bytes:
    """
    Build a k-pair MSM input that resists MSM shortcuts.

    Identical points would let the precompile factor out (sum sᵢ)·P, and
    identical scalars would let Pippenger bucket every term together. Pairing
    distinct points with distinct full-width scalars forces the full k-term
    computation. The scalars are above the subgroup order, as some libraries
    multiply faster by a reduced scalar.
    """
    rng = random.Random(0)
    parts = [
        bytes(generate_point(i))
        + bytes(bls12381_spec.Scalar(rng.randint(2**255, 2**256 - 1)))
        for i in range(k)
    ]
    return Bytes(b"".join(parts))


def _precompile_gas(fork: Fork, address: int, input_size: int) -> int:
    """Return the gas charged by a precompile."""
    gas_functions = build_gas_calculation_function_map(fork.gas_costs())
    return gas_functions[address](input_size)


def _map_sender_balance(
    fork: Fork, point_size: int, offset: int = 0
) -> Bytecode:
    """
    Map the sender balance to a curve point in the zeroed memory at `offset`.

    All transactions of the block have the same sender, whose balance falls
    with each of them, so the point is different in every transaction.
    """
    map_address = (
        bls12381_spec.Spec.MAP_FP_TO_G1
        if point_size == G1_SIZE
        else bls12381_spec.Spec.MAP_FP2_TO_G2
    )
    field_size = point_size // 2
    return Op.MSTORE(
        offset + 32, Op.BALANCE(Op.ORIGIN, address_warm=True)
    ) + Op.POP(
        Op.STATICCALL(
            address=map_address,
            args_offset=offset,
            args_size=field_size,
            ret_offset=offset,
            ret_size=point_size,
            # gas accounting
            address_warm=True,
            inner_call_cost=_precompile_gas(fork, map_address, field_size),
        )
    )


@pytest.mark.repricing
@pytest.mark.parametrize(
    "precompile_address,point_size,operand,target",
    [
        pytest.param(
            bls12381_spec.Spec.G1ADD,
            G1_SIZE,
            bls12381_spec.Spec.P1,
            Precompile.BLS12_G1ADD,
            id="bls12_g1add",
        ),
        pytest.param(
            bls12381_spec.Spec.G2ADD,
            G2_SIZE,
            bls12381_spec.Spec.P2,
            Precompile.BLS12_G2ADD,
            id="bls12_g2add",
        ),
        pytest.param(
            bls12381_spec.Spec.MAP_FP_TO_G1,
            G1_SIZE,
            b"",
            Precompile.BLS12_MAP_FP_TO_G1,
            id="bls12_fp_to_g1",
        ),
        pytest.param(
            bls12381_spec.Spec.MAP_FP2_TO_G2,
            G2_SIZE,
            b"",
            Precompile.BLS12_MAP_FP2_TO_G2,
            id="bls12_fp_to_g2",
        ),
    ],
)
def test_bls12_381_uncachable(
    benchmark_test: BenchmarkTestFiller,
    fork: Fork,
    gas_benchmark_value: int,
    precompile_address: int,
    point_size: int,
    operand: bytes,
    target: OpcodeTarget,
) -> None:
    """Benchmark precompiles with each output point being the next input."""
    if precompile_address not in fork.precompiles():
        pytest.skip("Precompile not enabled")

    # The maps have no operand and read only the x coordinate of the point.
    input_size = point_size + len(operand) if operand else point_size // 2
    attack_block = Op.POP(
        Op.STATICCALL(
            address=precompile_address,
            args_offset=Op.PUSH0,
            args_size=input_size,
            ret_offset=Op.PUSH0,
            ret_size=point_size,
            # gas accounting
            address_warm=True,
            inner_call_cost=_precompile_gas(
                fork, precompile_address, input_size
            ),
        )
    )

    benchmark_test(
        target_opcode=target,
        code_generator=JumpLoopGenerator(
            setup=_map_sender_balance(fork, point_size)
            + Op.CALLDATACOPY(point_size, 0, Op.CALLDATASIZE),
            attack_block=attack_block,
            tx_kwargs={"data": operand},
        ),
        expected_opcode_count=looped_opcode_count(
            Op.STATICCALL, attack_block, gas_benchmark_value, fork
        ),
    )


def _benchmark_expensive_calls(
    benchmark_test: BenchmarkTestFiller,
    pre: Alloc,
    fork: Fork,
    gas_benchmark_value: int,
    *,
    target: OpcodeTarget,
    setup: Bytecode,
    body: Bytecode,
    precompile_gas: int,
) -> None:
    """
    Benchmark a loop with one precompile call of `precompile_gas`.

    The number of iterations is computed in advance, so that no call runs out
    of gas.
    """
    # CALLDATA[0:32] = number of iterations
    code = IteratingBytecode(
        setup=setup + Op.CALLDATALOAD(0),
        iterating=While(body=body, condition=DECREMENT_COUNTER_CONDITION),
        iterating_subcall=precompile_gas,
        cleanup=Op.STOP,
    )

    def calldata(iteration_count: int, start_iteration: int) -> bytes:
        del start_iteration
        return Hash(iteration_count)

    contract_address = pre.deploy_contract(code=code)
    with TestPhaseManager.execution():
        txs = list(
            code.transactions_by_gas_limit(
                fork=fork,
                gas_limit=gas_benchmark_value,
                sender=pre.fund_eoa(),
                to=contract_address,
                calldata=calldata,
            )
        )
    if not txs:
        pytest.skip("Benchmark gas value cannot cover a single call.")

    benchmark_test(
        target_opcode=target,
        blocks=[Block(txs=txs)],
        expected_benchmark_gas_used=sum(tx.gas_cost for tx in txs),
    )


@pytest.mark.repricing
@pytest.mark.parametrize(
    "precompile_address,point_size,generate_point,target",
    [
        pytest.param(
            bls12381_spec.Spec.G1MSM,
            G1_SIZE,
            _generate_bls12_g1_point,
            Precompile.BLS12_G1MSM,
            id="bls12_g1msm",
        ),
        pytest.param(
            bls12381_spec.Spec.G2MSM,
            G2_SIZE,
            _generate_bls12_g2_point,
            Precompile.BLS12_G2MSM,
            id="bls12_g2msm",
        ),
    ],
)
@pytest.mark.parametrize(
    "k",
    [
        1,
        2,
        # A G2 MSM at k=128 costs 1.5M gas.
        pytest.param(128, marks=pytest.mark.slow),
    ],
)
def test_bls12_msm(
    benchmark_test: BenchmarkTestFiller,
    pre: Alloc,
    fork: Fork,
    gas_benchmark_value: int,
    precompile_address: int,
    point_size: int,
    generate_point: Callable[[int], Bytes],
    target: OpcodeTarget,
    k: int,
) -> None:
    """Benchmark a BLS12 MSM with each output being the next first point."""
    if precompile_address not in fork.precompiles():
        pytest.skip(f"{target} precompile not enabled")

    input_data = _msm_worstcase_input(k, generate_point)
    input_data = Bytes(bytes(point_size) + input_data[point_size:])

    _benchmark_expensive_calls(
        benchmark_test,
        pre,
        fork,
        gas_benchmark_value,
        target=target,
        setup=_load_input_from_code(pre, fork, input_data)
        + _map_sender_balance(fork, point_size),
        body=Op.POP(
            Op.STATICCALL(
                address=precompile_address,
                args_size=len(input_data),
                ret_size=point_size,
                # gas accounting
                address_warm=True,
            )
        ),
        precompile_gas=_precompile_gas(
            fork, precompile_address, len(input_data)
        ),
    )


@pytest.mark.repricing
@pytest.mark.parametrize("num_pairs", [1, 24])
def test_bls12_pairing(
    benchmark_test: BenchmarkTestFiller,
    pre: Alloc,
    fork: Fork,
    gas_benchmark_value: int,
    num_pairs: int,
) -> None:
    """Benchmark BLS12_PAIRING, changing the first G1 point in every call."""
    g1add, pairing = bls12381_spec.Spec.G1ADD, bls12381_spec.Spec.PAIRING
    if pairing not in fork.precompiles():
        pytest.skip("BLS12_PAIRING precompile not enabled")

    # Memory: the G1 point added in every iteration, then the pairs.
    pairs = b"".join(
        _generate_bls12_g1_point(2 * i) + _generate_bls12_g2_point(2 * i + 1)
        for i in range(num_pairs)
    )
    input_data = Bytes(
        bls12381_spec.Spec.P1 + bytes(G1_SIZE) + pairs[G1_SIZE:]
    )

    add_to_first_point = Op.POP(
        Op.STATICCALL(
            address=g1add,
            args_size=2 * G1_SIZE,
            ret_offset=G1_SIZE,
            ret_size=G1_SIZE,
            # gas accounting
            address_warm=True,
            inner_call_cost=_precompile_gas(fork, g1add, 2 * G1_SIZE),
        )
    )
    _benchmark_expensive_calls(
        benchmark_test,
        pre,
        fork,
        gas_benchmark_value,
        target=Precompile.BLS12_PAIRING,
        setup=_load_input_from_code(pre, fork, input_data)
        + _map_sender_balance(fork, G1_SIZE, offset=G1_SIZE),
        body=add_to_first_point
        + Op.POP(
            Op.STATICCALL(
                address=pairing,
                args_offset=G1_SIZE,
                args_size=len(pairs),
                # gas accounting
                address_warm=True,
            )
        ),
        precompile_gas=_precompile_gas(fork, pairing, len(pairs)),
    )
