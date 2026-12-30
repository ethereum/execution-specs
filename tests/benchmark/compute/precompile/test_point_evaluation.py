"""Benchmark POINT EVALUATION precompile."""

import pytest
from execution_testing import (
    Alloc,
    BenchmarkTestFiller,
    Conditional,
    Fork,
    Op,
    ReceiptStatusExpected,
    Transaction,
    WhileGas,
)

from tests.benchmark.helper.precompile import Precompile
from tests.cancun.eip4844_blobs.common import G1_GENERATOR
from tests.cancun.eip4844_blobs.spec import PointEvaluationInput
from tests.cancun.eip4844_blobs.spec import Spec as BlobsSpec

# The trusted setup point [s]G1, which is the commitment to p(x) = x.
SETUP_G1_MONOMIAL_1 = bytes.fromhex(
    "ad3eb50121139aa34db1d545093ac9374ab7bca2c0f3bf28"
    "e27c8dcd8fc7cb42d25926fc0c97b336e9f0fb35e5a04c81"
)


@pytest.mark.repricing
def test_point_evaluation(
    benchmark_test: BenchmarkTestFiller,
    pre: Alloc,
    fork: Fork,
    gas_benchmark_value: int,
) -> None:
    """
    Benchmark POINT EVALUATION with a different valid input in every call.

    For the polynomial p(x) = x, y is equal to z and the proof is the G1
    generator for every z.
    """
    input_data = bytes(
        PointEvaluationInput(
            versioned_hash=BlobsSpec.kzg_to_versioned_hash(
                SETUP_G1_MONOMIAL_1
            ),
            z=0,
            y=0,
            commitment=SETUP_G1_MONOMIAL_1,
            proof=G1_GENERATOR,
        )
    )
    z_offset, y_offset = 32, 64

    # All transactions of the block have the same sender, whose balance falls
    # with each of them, so every transaction has different z values.
    setup = Op.CALLDATACOPY(0, 0, Op.CALLDATASIZE) + Op.MSTORE(
        z_offset, Op.BALANCE(Op.ORIGIN)
    )
    # Each z is the hash of the previous one, cut to 254 bits to be below the
    # BLS modulus.
    set_z_and_y = Op.MSTORE(
        z_offset, Op.SHR(2, Op.SHA3(z_offset, 32, data_size=32))
    ) + Op.MSTORE(y_offset, Op.MLOAD(z_offset))

    precompile_gas = fork.gas_costs().PRECOMPILE_POINT_EVALUATION
    point_evaluation = Conditional(
        condition=Op.STATICCALL(
            address=BlobsSpec.POINT_EVALUATION_PRECOMPILE_ADDRESS,
            args_size=len(input_data),
            # gas accounting
            address_warm=True,
            inner_call_cost=precompile_gas,
        ),
        if_false=Op.REVERT(0, 0),
    )
    loop = WhileGas(
        body=set_z_and_y + point_evaluation,
        fork=fork,
        # The part of the gas a call cannot forward.
        extra_gas=fork.min_gas_for_call_forward(precompile_gas)
        - precompile_gas,
    )

    benchmark_test(
        target_opcode=Precompile.POINT_EVALUATION,
        tx=Transaction(
            to=pre.deploy_contract(code=setup + loop),
            sender=pre.fund_eoa(),
            data=input_data,
        ),
        skip_gas_used_validation=True,
        expected_opcode_count=gas_benchmark_value // loop.gas_cost(fork),
        verifications=[ReceiptStatusExpected()],
    )
