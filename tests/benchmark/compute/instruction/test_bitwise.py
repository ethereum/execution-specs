"""
Benchmark bitwise instructions.

Supported Opcodes:
- AND
- OR
- XOR
- NOT
- BYTE
- SHL
- SHR
- SAR
- CLZ
"""

import random
from typing import Callable

import pytest
from execution_testing import (
    Alloc,
    BenchmarkTestFiller,
    Bytecode,
    Fork,
    JumpLoopGenerator,
    Op,
    Transaction,
)

from tests.benchmark.helper.numeric import (
    DEFAULT_BINOP_ARGS,
    make_dup,
    sar,
    shl,
    shr,
)


@pytest.mark.repricing
@pytest.mark.parametrize(
    "opcode,opcode_args",
    [
        (
            Op.AND,
            DEFAULT_BINOP_ARGS,
        ),
        (
            Op.OR,
            DEFAULT_BINOP_ARGS,
        ),
        (
            Op.XOR,
            DEFAULT_BINOP_ARGS,
        ),
        (
            Op.BYTE,  # Keep extracting the last byte: 0x2F.
            (
                31,
                0xFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFEFFFFFC2F,
            ),
        ),
    ],
    ids=lambda param: "" if isinstance(param, tuple) else param,
)
def test_bitwise(
    benchmark_test: BenchmarkTestFiller,
    opcode: Op,
    opcode_args: tuple[int, int],
) -> None:
    """
    Benchmark binary instructions (takes two args, pushes one value).
    The execution starts with two initial values on the stack
    The stack is balanced by the DUP2 instruction.
    """
    tx_data = b"".join(
        arg.to_bytes(32, byteorder="big") for arg in opcode_args
    )

    setup = Op.CALLDATALOAD(0) + Op.CALLDATALOAD(32) + Op.DUP2 + Op.DUP2
    attack_block = Op.DUP2 + opcode
    cleanup = Op.POP + Op.POP + Op.DUP2 + Op.DUP2
    benchmark_test(
        target_opcode=opcode,
        code_generator=JumpLoopGenerator(
            setup=setup,
            attack_block=attack_block,
            cleanup=cleanup,
            tx_kwargs={"data": tx_data},
        ),
    )


@pytest.mark.repricing
def test_not_op(
    benchmark_test: BenchmarkTestFiller,
) -> None:
    """
    Benchmark NOT instruction (takes one arg, pushes one value).
    """
    benchmark_test(
        target_opcode=Op.NOT,
        code_generator=JumpLoopGenerator(setup=Op.PUSH0, attack_block=Op.NOT),
    )


@pytest.mark.parametrize(
    "opcode,shift_fn",
    [
        pytest.param(Op.SHL, shl, id="opcode_SHL"),
        pytest.param(Op.SHR, shr, id="opcode_SHR"),
        pytest.param(Op.SAR, sar, id="opcode_SAR"),
    ],
)
@pytest.mark.parametrize(
    "shift_amounts",
    [
        pytest.param(
            # Small amounts that are not multiples of 8 move bits across
            # every byte and 64-bit word.
            [x for x in range(1, 18) if x % 8],
            id="small",
            marks=pytest.mark.repricing,
        ),
        pytest.param([256], id="word size"),
        pytest.param([2**255], id="unrepresentable as a bit index"),
    ],
)
def test_shifts(
    benchmark_test: BenchmarkTestFiller,
    pre: Alloc,
    fork: Fork,
    opcode: Op,
    shift_fn: Callable[[int, int], int],
    shift_amounts: list[int],
    gas_benchmark_value: int,
) -> None:
    """
    Benchmark shift instructions with random values.

    Each value is a random 256-bit word, pushed and then shifted once by
    every amount from a pool on the stack, in a random order. With the
    small amounts the value never becomes 0 or -1, and SAR sees both
    signs.
    """
    rng = random.Random(1)
    pool = [
        (make_dup(len(shift_amounts) - i), amount)
        for i, amount in enumerate(shift_amounts)
    ]
    setup = sum((Op.PUSH32[amount] for amount in shift_amounts), Bytecode())
    code_prefix = setup + Op.JUMPDEST
    code_suffix = Op.JUMP(len(setup))
    room = fork.max_code_size() - len(code_prefix) - len(code_suffix)
    block_size = len(Op.PUSH32[0]) + 2 * len(pool) + len(Op.POP)
    body = Bytecode()

    for _ in range(room // block_size):
        value = rng.getrandbits(256)
        body += Op.PUSH32[value]
        # A new order for every value, so the instruction sequence does
        # not repeat.
        for dup, amount in rng.sample(pool, len(pool)):
            body += dup + opcode
            if amount < 256:
                value = shift_fn(value, amount)
                assert value not in (0, 2**256 - 1)
        body += Op.POP

    tx = Transaction(
        to=pre.deploy_contract(code=code_prefix + body + code_suffix),
        gas_limit=gas_benchmark_value,
        sender=pre.fund_eoa(),
    )
    benchmark_test(target_opcode=opcode, tx=tx)


@pytest.mark.repricing
@pytest.mark.valid_from("Osaka")
def test_clz_same(benchmark_test: BenchmarkTestFiller) -> None:
    """Benchmark CLZ instruction with same input."""
    magic_value = 248  # CLZ(248) = 248
    benchmark_test(
        target_opcode=Op.CLZ,
        code_generator=JumpLoopGenerator(
            setup=Op.PUSH1(magic_value), attack_block=Op.CLZ
        ),
    )


@pytest.mark.valid_from("Osaka")
def test_clz_diff(
    benchmark_test: BenchmarkTestFiller,
    pre: Alloc,
    fork: Fork,
) -> None:
    """Benchmark CLZ instruction with different input."""
    max_code_size = fork.max_code_size()

    code_prefix = Op.JUMPDEST
    code_suffix = Op.PUSH0 + Op.JUMP

    available_code_size = max_code_size - len(code_prefix) - len(code_suffix)

    code_seq = Bytecode()

    for i in range(available_code_size):
        value = (2**256 - 1) >> (i % 256)
        clz_op = Op.CLZ(value) + Op.POP
        if len(code_seq) + len(clz_op) > available_code_size:
            break
        code_seq += clz_op

    attack_code = code_prefix + code_seq + code_suffix
    assert len(attack_code) <= max_code_size

    tx = Transaction(
        to=pre.deploy_contract(code=attack_code),
        sender=pre.fund_eoa(),
    )

    benchmark_test(
        target_opcode=Op.CLZ,
        tx=tx,
    )
