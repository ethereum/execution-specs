"""
Benchmark call frame context instructions.

Supported Opcodes:
- ADDRESS
- CALLER
- CALLVALUE
- CALLDATASIZE
- CALLDATACOPY
- CALLDATALOAD
- RETURNDATASIZE
- RETURNDATACOPY
"""

import pytest
from execution_testing import (
    Alloc,
    BenchmarkTestFiller,
    Bytecode,
    Bytes,
    ExtCallGenerator,
    Fork,
    JumpLoopGenerator,
    Op,
)


@pytest.mark.repricing
@pytest.mark.parametrize(
    "opcode",
    [
        Op.ADDRESS,
        Op.CALLER,
    ],
)
def test_call_frame_context_ops(
    benchmark_test: BenchmarkTestFiller,
    opcode: Op,
) -> None:
    """Benchmark call zero-parameter instructions."""
    benchmark_test(
        target_opcode=opcode,
        code_generator=ExtCallGenerator(attack_block=opcode),
    )


@pytest.mark.repricing
def test_calldatasize(benchmark_test: BenchmarkTestFiller) -> None:
    """Benchmark CALLDATASIZE instruction."""
    benchmark_test(
        target_opcode=Op.CALLDATASIZE,
        code_generator=ExtCallGenerator(attack_block=Op.CALLDATASIZE),
    )


@pytest.mark.repricing(non_zero_value=True)
@pytest.mark.parametrize("non_zero_value", [True, False])
def test_callvalue_from_origin(
    benchmark_test: BenchmarkTestFiller,
    non_zero_value: bool,
) -> None:
    """
    Benchmark CALLVALUE instruction from origin.
    """
    benchmark_test(
        target_opcode=Op.CALLVALUE,
        code_generator=JumpLoopGenerator(
            attack_block=Op.POP(Op.CALLVALUE),
            tx_kwargs={"value": int(non_zero_value)},
        ),
    )


@pytest.mark.parametrize("non_zero_value", [True, False])
def test_callvalue_from_call(
    benchmark_test: BenchmarkTestFiller,
    pre: Alloc,
    non_zero_value: bool,
    fork: Fork,
) -> None:
    """
    Benchmark CALLVALUE instruction from call.
    """
    code_address = pre.deploy_contract(
        code=Op.CALLVALUE * fork.max_stack_height()
    )
    benchmark_test(
        code_generator=JumpLoopGenerator(
            attack_block=Op.POP(
                Op.CALL(
                    address=code_address,
                    value=int(non_zero_value),
                    args_offset=Op.PUSH0,
                    args_size=Op.PUSH0,
                    ret_offset=Op.PUSH0,
                    ret_size=Op.PUSH0,
                )
            ),
            tx_kwargs={"value": 10**18},
        ),
    )


@pytest.mark.repricing
@pytest.mark.parametrize("calldata_size", [0, 32])
def test_calldataload(
    benchmark_test: BenchmarkTestFiller, calldata_size: int
) -> None:
    """Benchmark CALLDATALOAD instruction."""
    # Empty calldata makes every load read past the calldata end.
    benchmark_test(
        target_opcode=Op.CALLDATALOAD,
        code_generator=ExtCallGenerator(
            attack_block=Op.CALLDATALOAD(Op.PUSH0),
            tx_kwargs={"data": bytes(range(calldata_size))},
        ),
    )


@pytest.mark.repricing(calldata_size=31)
@pytest.mark.parametrize("calldata_size", [0, 31, 32])
def test_calldataload_chained(
    benchmark_test: BenchmarkTestFiller, calldata_size: int
) -> None:
    """
    Benchmark CALLDATALOAD taking its offset from the previous load.

    The calldata is all zeros, so every load reads offset 0. An input of 1
    to 31 bytes makes every load a partial, zero-padded word.
    """
    benchmark_test(
        target_opcode=Op.CALLDATALOAD,
        code_generator=JumpLoopGenerator(
            setup=Op.PUSH0,
            attack_block=Op.CALLDATALOAD,
            tx_kwargs={"data": b"\x00" * calldata_size},
        ),
    )


@pytest.mark.repricing
@pytest.mark.parametrize(
    "calldata_size,src_offset",
    [(0, 0), (32, 0), (32, 1), (256, 0), (256, 1), (1024, 0), (1024, 1)],
)
def test_calldatacopy_from_origin(
    benchmark_test: BenchmarkTestFiller,
    calldata_size: int,
    src_offset: int,
) -> None:
    """Benchmark CALLDATACOPY copying the whole calldata to memory."""
    # Source offset 1 reads one byte past the calldata end.
    benchmark_test(
        target_opcode=Op.CALLDATACOPY,
        code_generator=JumpLoopGenerator(
            attack_block=Op.CALLDATACOPY(0, src_offset, Op.CALLDATASIZE),
            tx_kwargs={"data": Bytes([i % 256 for i in range(calldata_size)])},
        ),
    )


@pytest.mark.parametrize(
    "calldata_size,src_offset",
    [(0, 0), (32, 0), (32, 1), (256, 0), (256, 1), (1024, 0), (1024, 1)],
)
def test_calldatacopy_from_call(
    benchmark_test: BenchmarkTestFiller,
    calldata_size: int,
    src_offset: int,
) -> None:
    """Benchmark CALLDATACOPY copying the whole calldata of a call."""
    # Source offset 1 reads one byte past the calldata end.
    benchmark_test(
        target_opcode=Op.CALLDATACOPY,
        code_generator=ExtCallGenerator(
            attack_block=Op.CALLDATACOPY(0, src_offset, Op.CALLDATASIZE),
            tx_kwargs={"data": Bytes([i % 256 for i in range(calldata_size)])},
        ),
    )


@pytest.mark.repricing
def test_returndatasize_nonzero(
    benchmark_test: BenchmarkTestFiller,
    pre: Alloc,
) -> None:
    """Benchmark RETURNDATASIZE instruction with non-zero buffer."""
    benchmark_test(
        target_opcode=Op.RETURNDATASIZE,
        code_generator=JumpLoopGenerator(
            setup=Op.STATICCALL(
                address=pre.deploy_contract(code=Op.RETURN(0, 32))
            ),
            attack_block=Op.POP(Op.RETURNDATASIZE),
        ),
    )


def test_returndatasize_zero(
    benchmark_test: BenchmarkTestFiller,
) -> None:
    """Benchmark RETURNDATASIZE instruction with zero buffer."""
    benchmark_test(
        target_opcode=Op.RETURNDATASIZE,
        code_generator=ExtCallGenerator(attack_block=Op.RETURNDATASIZE),
    )


@pytest.mark.repricing
@pytest.mark.parametrize(
    "return_size,dst_offset",
    [(0, 0), (32, 0), (32, 1), (256, 0), (256, 1), (1024, 0), (1024, 1)],
)
def test_returndatacopy(
    benchmark_test: BenchmarkTestFiller,
    pre: Alloc,
    return_size: int,
    dst_offset: int,
) -> None:
    """Benchmark RETURNDATACOPY copying the whole return data to memory."""
    # Size 0 makes no call, leaving the return data empty.
    call = Bytecode()
    if return_size > 0:
        # GAS writes different bytes at the start, middle and end.
        call = Op.STATICCALL(
            address=pre.deploy_contract(
                code=Op.MSTORE8(0, Op.GAS)
                + Op.MSTORE8(return_size // 2, Op.GAS)
                + Op.MSTORE8(return_size - 1, Op.GAS)
                + Op.RETURN(0, return_size)
            )
        )

    benchmark_test(
        target_opcode=Op.RETURNDATACOPY,
        code_generator=JumpLoopGenerator(
            setup=call,
            attack_block=Op.RETURNDATACOPY(
                dst_offset, Op.PUSH0, Op.RETURNDATASIZE
            ),
            cleanup=call,
        ),
    )
