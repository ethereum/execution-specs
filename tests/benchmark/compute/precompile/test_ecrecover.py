"""Benchmark ECRECOVER precompile."""

from dataclasses import replace

import pytest
from execution_testing import (
    Alloc,
    BenchmarkTestFiller,
    Fork,
    Op,
)

from tests.benchmark.helper.ecrecover import (
    DIGEST,
    RecoveryMemory,
    benchmark_recovery,
    recovery,
    recovery_call,
    recovery_loop,
    step_hash,
    stepped,
    stepping_input,
    stepping_recovery,
)
from tests.frontier.precompiles.spec import EcrecoverInput
from tests.frontier.precompiles.spec import Spec as EcrecoverSpec


@pytest.mark.repricing
@pytest.mark.parametrize(
    "invalid_fields",
    [
        pytest.param({}, id="ecrecover"),
        pytest.param({"v": 29}, id="failure_malformed_v"),
        pytest.param({"r": 0}, id="failure_invalid_r"),
        pytest.param({"s": EcrecoverSpec.SECP256K1N}, id="failure_invalid_s"),
    ],
)
def test_ecrecover(
    benchmark_test: BenchmarkTestFiller,
    pre: Alloc,
    fork: Fork,
    gas_benchmark_value: int,
    invalid_fields: dict[str, int],
) -> None:
    """
    Benchmark ECRECOVER precompile with unique input per call.

    Each call moves the hash on, so every call receives a distinct input,
    avoiding precompile result caching in clients.
    """
    signature = replace(
        EcrecoverInput.signed(pre.fund_eoa(amount=0), DIGEST),
        **invalid_fields,
    )
    recovered = not invalid_fields
    memory = RecoveryMemory()
    code = recovery_loop(
        body=recovery(memory, returns_address=recovered),
        # Every hash recovers a signer no call has accessed yet.
        recovery_gas=fork.ecrecover_gas(
            recovered=recovered, address_warm=False
        ),
        memory=memory,
        # The signer differs on every call, so only check that one was
        # recovered.
        check=Op.MLOAD(memory.output) if recovered else None,
    )
    benchmark_recovery(
        benchmark_test,
        pre,
        fork,
        gas_benchmark_value,
        code=code,
        input_at=lambda index: replace(
            signature, msg_hash=signature.msg_hash + index
        ),
    )


@pytest.mark.repricing
def test_ecrecover_failure_at_infinity(
    benchmark_test: BenchmarkTestFiller,
    pre: Alloc,
    fork: Fork,
    gas_benchmark_value: int,
) -> None:
    """
    Benchmark ECRECOVER on inputs that pass every check and fail only once
    the full recovery yields the point at infinity.
    """
    signature, s_step = stepping_input(
        pre.fund_eoa(amount=0), at_infinity=True
    )
    memory = RecoveryMemory()
    code = recovery_loop(
        body=stepping_recovery(memory, returns_address=False),
        recovery_gas=fork.ecrecover_gas(recovered=False, address_warm=False),
        memory=memory,
    )
    benchmark_recovery(
        benchmark_test,
        pre,
        fork,
        gas_benchmark_value,
        code=code,
        input_at=lambda index: stepped(signature, s_step, index),
        s_step=s_step,
    )


@pytest.mark.repricing
@pytest.mark.valid_from("EIP8151")
def test_ecrecover_out_of_gas_after_recovery(
    benchmark_test: BenchmarkTestFiller,
    pre: Alloc,
    fork: Fork,
    gas_benchmark_value: int,
) -> None:
    """
    Benchmark ECRECOVER given only its base cost: recovery succeeds, then
    the code check runs out of gas.
    """
    signature = EcrecoverInput.signed(pre.fund_eoa(amount=0), DIGEST)
    base_gas = fork.ecrecover_gas(recovered=False, address_warm=False)
    memory = RecoveryMemory()
    # The hash only moves on when the call halts, so a call that succeeds
    # keeps the loop running until the transaction runs out of gas.
    # Enough to recover, too little for the cheapest account access.
    assert (
        fork.gas_costs().PRECOMPILE_ECRECOVER
        <= base_gas
        < fork.ecrecover_gas(recovered=True, address_warm=True)
    )
    body = step_hash(memory, Op.ISZERO(recovery_call(memory, gas=base_gas)))
    code = recovery_loop(body=body, recovery_gas=base_gas, memory=memory)
    benchmark_recovery(
        benchmark_test,
        pre,
        fork,
        gas_benchmark_value,
        code=code,
        input_at=lambda index: replace(
            signature, msg_hash=signature.msg_hash + index
        ),
    )
