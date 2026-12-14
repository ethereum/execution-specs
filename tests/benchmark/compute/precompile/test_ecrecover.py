"""Benchmark ECRECOVER precompile."""

from dataclasses import replace

import pytest
from execution_testing import (
    EOA,
    AccessList,
    Alloc,
    BenchmarkTestFiller,
    Bytecode,
    Bytes,
    Fork,
    JumpLoopGenerator,
    Op,
    Transaction,
)

from tests.benchmark.helper.precompile import Precompile, SignerKind
from tests.bogota.eip8151_account_code_restricted_ecrecover.spec import (
    Spec as AccountCodeSpec,
)
from tests.frontier.precompiles.spec import EcrecoverInput
from tests.frontier.precompiles.spec import Spec as EcrecoverSpec

DIGEST = Bytes(b"ecrecover benchmark").keccak256()
"""Message hash that every signer signs."""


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
    invalid_fields: dict[str, int],
) -> None:
    """
    Benchmark ECRECOVER precompile with unique input per call.

    Each loop iteration increments the hash at memory[0] by
    the STATICCALL success flag (1) so every call receives a
    distinct input, avoiding precompile result caching in
    clients.
    """
    signature = EcrecoverInput.signed(pre.fund_eoa(amount=0), DIGEST)
    attack_block = Op.MSTORE(
        Op.PUSH0,
        Op.ADD(
            Op.MLOAD(Op.PUSH0),
            Op.STATICCALL(
                gas=Op.GAS,
                address=EcrecoverSpec.ECRECOVER,
                args_offset=Op.PUSH0,
                args_size=Op.CALLDATASIZE,
                ret_offset=0x80,
                ret_size=0x20,
            ),
        ),
    )

    benchmark_test(
        target_opcode=Precompile.ECRECOVER,
        code_generator=JumpLoopGenerator(
            setup=Op.CALLDATACOPY(Op.PUSH0, Op.PUSH0, Op.CALLDATASIZE),
            attack_block=attack_block,
            tx_kwargs={"data": replace(signature, **invalid_fields)},
        ),
    )


def stepping_input(signer: EOA, *, at_infinity: bool = False) -> bytes:
    """
    Return a signature by `signer`, followed by the step that keeps it a
    signature by `signer` when added to `s` as the hash grows by one.

    With `at_infinity`, every recovery instead runs to its end and yields
    the point at infinity.
    """
    # With the nonce fixed, `s = (hash + r * key) / nonce`, so `s` grows by
    # the nonce's inverse per hash increment and recovery keeps `key`.
    signature = EcrecoverInput.signed(signer, DIGEST)
    assert signer.key is not None
    key = int.from_bytes(signer.key)
    s_step = (
        signature.s
        * pow(
            signature.msg_hash + signature.r * key,
            -1,
            EcrecoverSpec.SECP256K1N,
        )
        % EcrecoverSpec.SECP256K1N
    )
    if at_infinity:
        # Recovery yields `(s * R - hash * G) / r` with `R = nonce * G`,
        # which is the point at infinity when `s = hash / nonce`.
        signature = replace(
            signature, s=signature.msg_hash * s_step % EcrecoverSpec.SECP256K1N
        )
    return bytes(signature) + s_step.to_bytes(32, "big")


def stepping_recovery(input_offset: int) -> Bytecode:
    """
    Recover the `stepping_input` at `input_offset`, then step it to the next
    signature by the same signer.
    """
    s_offset = input_offset + 96
    step_offset = input_offset + EcrecoverInput.size()
    offset = Op.PUSH0 if input_offset == 0 else input_offset
    return Op.MSTORE(
        offset,
        Op.ADD(
            Op.MLOAD(offset),
            Op.STATICCALL(
                gas=Op.GAS,
                address=EcrecoverSpec.ECRECOVER,
                args_offset=offset,
                args_size=EcrecoverInput.size(),
                ret_offset=step_offset + 32,
                ret_size=32,
            ),
        ),
    ) + Op.MSTORE(
        s_offset,
        Op.ADDMOD(
            Op.MLOAD(s_offset), Op.MLOAD(step_offset), EcrecoverSpec.SECP256K1N
        ),
    )


@pytest.mark.repricing
def test_ecrecover_failure_at_infinity(
    benchmark_test: BenchmarkTestFiller,
    pre: Alloc,
) -> None:
    """
    Benchmark ECRECOVER on inputs that pass every check and fail only once
    the full recovery yields the point at infinity.
    """
    signer = pre.fund_eoa(amount=0)
    benchmark_test(
        target_opcode=Precompile.ECRECOVER,
        code_generator=JumpLoopGenerator(
            setup=Op.CALLDATACOPY(Op.PUSH0, Op.PUSH0, Op.CALLDATASIZE),
            attack_block=stepping_recovery(0),
            tx_kwargs={"data": stepping_input(signer, at_infinity=True)},
        ),
    )


@pytest.mark.repricing
@pytest.mark.valid_from("EIP8151")
def test_ecrecover_out_of_gas_after_recovery(
    benchmark_test: BenchmarkTestFiller,
    pre: Alloc,
    fork: Fork,
) -> None:
    """
    Benchmark ECRECOVER given only its base cost: recovery succeeds, then
    the code check runs out of gas.
    """
    signature = EcrecoverInput.signed(pre.fund_eoa(amount=0), DIGEST)
    # The halted call returns 0, so the hash is stepped on its own.
    attack_block = Op.POP(
        Op.STATICCALL(
            gas=fork.ecrecover_gas(recovered=False, address_warm=False),
            address=EcrecoverSpec.ECRECOVER,
            args_offset=Op.PUSH0,
            args_size=EcrecoverInput.size(),
            ret_offset=EcrecoverInput.size(),
            ret_size=32,
        )
    ) + Op.MSTORE(Op.PUSH0, Op.ADD(Op.MLOAD(Op.PUSH0), 1))
    benchmark_test(
        target_opcode=Precompile.ECRECOVER,
        code_generator=JumpLoopGenerator(
            setup=Op.CALLDATACOPY(Op.PUSH0, Op.PUSH0, Op.CALLDATASIZE),
            attack_block=attack_block,
            tx_kwargs={"data": signature},
        ),
    )


@pytest.mark.repricing
@pytest.mark.valid_from("EIP8151")
@pytest.mark.parametrize(
    "signer_kind",
    [
        pytest.param(kind, marks=pytest.mark.pre_alloc_mutable)
        if kind.is_rejected
        else kind
        for kind in SignerKind
    ],
)
def test_ecrecover_success_warm(
    benchmark_test: BenchmarkTestFiller,
    pre: Alloc,
    fork: Fork,
    signer_kind: SignerKind,
) -> None:
    """
    Benchmark ECRECOVER recovering one signer kept warm by the access list,
    whose code decides whether its address is returned.
    """
    match signer_kind:
        case SignerKind.EMPTY_CODE_ABSENT:
            signer = pre.fund_eoa(amount=0)
        case SignerKind.EMPTY_CODE_EXISTING:
            signer = pre.fund_eoa()
        case SignerKind.EIP7702_DELEGATION:
            signer = pre.fund_eoa(delegation=pre.deploy_contract(code=Op.STOP))
        case _:
            signer = pre.fund_eoa(code=signer_kind.rejected_code(fork))

    benchmark_test(
        target_opcode=Precompile.ECRECOVER,
        code_generator=JumpLoopGenerator(
            setup=Op.CALLDATACOPY(Op.PUSH0, Op.PUSH0, Op.CALLDATASIZE),
            attack_block=stepping_recovery(0),
            tx_kwargs={
                "data": stepping_input(signer),
                "access_list": [AccessList(address=signer, storage_keys=[])],
            },
        ),
    )


@pytest.mark.repricing
@pytest.mark.valid_from("EIP8151")
@pytest.mark.pre_alloc_mutable
@pytest.mark.parametrize(
    "vouch", [pytest.param(1, id="nonzero"), pytest.param(0, id="zero")]
)
def test_ecrecover_success_warm_vouch(
    benchmark_test: BenchmarkTestFiller,
    pre: Alloc,
    fork: Fork,
    gas_benchmark_value: int,
    vouch: int,
) -> None:
    """
    Benchmark ECRECOVER recovering the account running the loop, which
    writes `vouch` to the signature's vouch slot before every call.
    """
    # The vouch slot hashes the prefix and the input, so the input follows
    # the prefix in memory.
    input_offset = len(AccountCodeSpec.VOUCH_PREFIX)
    setup = Op.MSTORE(
        Op.PUSH0, AccountCodeSpec.VOUCH_PREFIX
    ) + Op.CALLDATACOPY(input_offset, Op.PUSH0, Op.CALLDATASIZE)
    # `PUSH1` even for a zero vouch, so both runs execute the same code.
    attack_block = Op.TSTORE(
        Op.SHA3(Op.PUSH0, input_offset + EcrecoverInput.size()),
        Op.PUSH1(vouch),
    ) + stepping_recovery(input_offset)
    loop = JumpLoopGenerator(setup=setup, attack_block=attack_block)
    signer = pre.fund_eoa(
        code=loop.generate_repeated_code(
            repeated_code=attack_block, setup=setup, fork=fork
        )
    )

    benchmark_test(
        target_opcode=Precompile.ECRECOVER,
        tx=Transaction(
            to=signer,
            data=stepping_input(signer),
            gas_limit=gas_benchmark_value,
            sender=pre.fund_eoa(),
        ),
    )
