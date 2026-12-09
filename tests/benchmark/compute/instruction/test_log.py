"""
Benchmark log instructions.

Supported Opcodes:
- LOG0
- LOG1
- LOG2
- LOG3
- LOG4
"""

import pytest
from execution_testing import (
    Alloc,
    BenchmarkTestFiller,
    Fork,
    Op,
    ReceiptStatusExpected,
    Transaction,
    WhileGas,
)


@pytest.mark.repricing
@pytest.mark.parametrize(
    "opcode",
    [
        Op.LOG0,
        Op.LOG1,
        Op.LOG2,
        Op.LOG3,
        Op.LOG4,
    ],
)
@pytest.mark.parametrize("data_size", [0, 32, 256, 1024])
def test_log(
    benchmark_test: BenchmarkTestFiller,
    pre: Alloc,
    fork: Fork,
    opcode: Op,
    data_size: int,
) -> None:
    """Benchmark LOG instructions whose logs reach the receipts."""
    topic_count = len(opcode.kwargs or []) - 2
    # GAS gives every topic a different value.
    log = opcode(
        Op.PUSH0, data_size, *[Op.GAS] * topic_count, data_size=data_size
    )
    # About 8192 gas a pass keeps the loop overhead under 1%.
    repeat = max(1, 8192 // log.gas_cost(fork))
    benchmark_test(
        target_opcode=opcode,
        tx=Transaction(
            to=pre.deploy_contract(
                code=WhileGas(body=log * repeat, fork=fork)
            ),
            sender=pre.fund_eoa(),
        ),
        skip_gas_used_validation=True,
        verifications=[ReceiptStatusExpected()],
    )
