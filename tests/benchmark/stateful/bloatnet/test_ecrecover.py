"""Benchmark ECRECOVER recovering distinct on-chain signers."""

from functools import cache
from typing import Any

import pytest
from execution_testing import (
    EOA,
    AccessList,
    Address,
    Alloc,
    BenchmarkTestFiller,
    Block,
    Bytes,
    Fork,
    IteratingBytecode,
    Op,
    While,
)

from tests.benchmark.helper.account_sender_receiver import (
    DELEGATE_BASE_KEY,
    SENDER_BASE_KEY,
    code_signer_base_key,
    expected_delegation,
)
from tests.benchmark.helper.account_verification import (
    AccountExpectation,
    register_target_range,
)
from tests.benchmark.helper.ecrecover import (
    RecoveryMemory,
    benchmark_recovery,
    recovery_loop,
    stepped,
    stepping_input,
    stepping_recovery,
)
from tests.benchmark.helper.precompile import Precompile, SignerKind
from tests.bogota.eip8151_account_code_restricted_ecrecover.spec import (
    Spec as AccountCodeSpec,
)
from tests.frontier.precompiles.spec import EcrecoverInput
from tests.frontier.precompiles.spec import Spec as EcrecoverSpec

DIGEST = Bytes(b"ecrecover benchmark").keccak256()
"""Message hash that every signer signs."""


@cache
def signature(base_key: int, index: int) -> bytes:
    """Return the `v || r || s` of signer `index` of a key range."""
    signed = bytes(EcrecoverInput.signed(EOA(key=base_key + index), DIGEST))
    return signed[-EcrecoverInput.signature_size() :]


@pytest.mark.repricing
@pytest.mark.valid_from("EIP8151")
@pytest.mark.parametrize("signer_kind", list(SignerKind))
@pytest.mark.parametrize(
    "address_warm",
    [pytest.param(False, id="cold"), pytest.param(True, id="warm")],
)
def test_ecrecover_success_distinct_signers(
    benchmark_test: BenchmarkTestFiller,
    pre: Alloc,
    fork: Fork,
    gas_benchmark_value: int,
    signer_kind: SignerKind,
    address_warm: bool,
    verified_accounts: dict,
) -> None:
    """
    Benchmark ECRECOVER recovering a different signer on every call, cold
    or warmed by the access list.
    """
    match signer_kind:
        case SignerKind.EMPTY_CODE_ABSENT:
            # A key range that no snapshot plants.
            base_key = int.from_bytes(
                Bytes(b"gas-repricings-absent-signer").keccak256(), "big"
            )
            expectation = AccountExpectation(is_existing_account=False)
        case SignerKind.EMPTY_CODE_EXISTING:
            base_key = SENDER_BASE_KEY
            expectation = AccountExpectation(min_balance=1)
        case SignerKind.EIP7702_DELEGATION:
            base_key = DELEGATE_BASE_KEY
            expectation = expected_delegation()
        case SignerKind.MAX_SIZE_CODE:
            # The `max_diff` code pattern of state-actor: each signer holds
            # its own address at bytes 12 to 31, so no two share a code
            # hash. Every copy starts with `STOP` and zero padding.
            base_key = code_signer_base_key(b"max_diff")
            expectation = AccountExpectation(code_prefix=bytes(Op.STOP * 12))
        case _:
            signer_code = signer_kind.rejected_code(fork)
            base_key = code_signer_base_key(signer_code)
            expectation = AccountExpectation(code_prefix=signer_code)

    # Memory holds the digest, the signature copied from the call data and
    # the output; the stack holds the call data offset.
    setup = (
        Op.MSTORE(Op.PUSH0, DIGEST, new_memory_size=32)
        + Op.MSTORE(
            EcrecoverInput.size(),
            Op.PUSH0,
            old_memory_size=32,
            new_memory_size=EcrecoverInput.size() + 32,
        )
        + Op.PUSH0
    )
    recovery = (
        Op.CALLDATACOPY(
            32,
            Op.DUP2,
            EcrecoverInput.signature_size(),
            data_size=EcrecoverInput.signature_size(),
        )
        + Op.POP(
            Op.STATICCALL(
                gas=Op.GAS,
                address=EcrecoverSpec.ECRECOVER,
                args_offset=Op.PUSH0,
                args_size=EcrecoverInput.size(),
                ret_offset=EcrecoverInput.size(),
                ret_size=32,
                # gas accounting
                address_warm=True,
            )
        )
        + Op.PUSH1(EcrecoverInput.signature_size())
        + Op.ADD
    )
    code = IteratingBytecode(
        setup=setup,
        iterating=While(
            body=recovery, condition=Op.GT(Op.CALLDATASIZE, Op.DUP1)
        ),
        iterating_subcall=fork.ecrecover_gas(
            recovered=True, address_warm=address_warm
        ),
    )

    def calldata(iteration_count: int, start_iteration: int) -> bytes:
        return b"".join(
            signature(base_key, index)
            for index in range(
                start_iteration, start_iteration + iteration_count
            )
        )

    def access_list(
        iteration_count: int, start_iteration: int
    ) -> list[AccessList]:
        return [
            AccessList(address=EOA(key=base_key + index), storage_keys=[])
            for index in range(
                start_iteration, start_iteration + iteration_count
            )
        ]

    tx_kwargs: dict[str, Any] = (
        {"access_list": access_list} if address_warm else {}
    )
    txs = list(
        code.transactions_by_gas_limit(
            fork=fork,
            gas_limit=gas_benchmark_value,
            sender=pre.fund_eoa(),
            to=pre.deploy_contract(code=code),
            calldata=calldata,
            **tx_kwargs,
        )
    )

    signer_count = sum(
        len(tx.data) // EcrecoverInput.signature_size() for tx in txs
    )
    register_target_range(
        pre,
        key=base_key,
        count=signer_count,
        expectation=expectation,
        address_of=lambda index: Address(
            EOA(key=base_key + index), label=str(signer_kind)
        ),
        verified_accounts=verified_accounts,
    )

    benchmark_test(
        pre=pre,
        post={},
        blocks=[Block(txs=txs)],
        target_opcode=Precompile.ECRECOVER,
        expected_benchmark_gas_used=sum(tx.gas_cost for tx in txs),
    )


@pytest.mark.repricing
@pytest.mark.valid_from("EIP8151")
@pytest.mark.parametrize("signer_kind", list(SignerKind))
def test_ecrecover_success_warm(
    benchmark_test: BenchmarkTestFiller,
    pre: Alloc,
    fork: Fork,
    gas_benchmark_value: int,
    signer_kind: SignerKind,
) -> None:
    """
    Benchmark ECRECOVER recovering one signer kept warm by the access list,
    whose code decides whether its address is returned.
    """
    # The signer never sends a transaction, so `execute` cannot defer its
    # balance: fund it with an explicit amount.
    match signer_kind:
        case SignerKind.EMPTY_CODE_ABSENT:
            signer = pre.fund_eoa(amount=0)
        case SignerKind.EMPTY_CODE_EXISTING:
            signer = pre.fund_eoa(amount=1)
        case SignerKind.EIP7702_DELEGATION:
            signer = pre.fund_eoa(
                amount=1, delegation=pre.deploy_contract(code=Op.STOP)
            )
        case SignerKind.MAX_SIZE_CODE:
            # The first `max_diff` signer the cold benchmark recovers: STOP
            # and zero padding, then its own address.
            signer = EOA(key=code_signer_base_key(b"max_diff"))
            pre.expect_account_state(signer, code_prefix=bytes(Op.STOP * 12))
        case _:
            # The snapshot plants the signer: the first account of the
            # code's known-key range.
            signer_code = signer_kind.rejected_code(fork)
            signer = EOA(key=code_signer_base_key(signer_code))
            pre.expect_account_state(signer, code_prefix=signer_code)

    signature, s_step = stepping_input(signer)
    memory = RecoveryMemory()
    code = recovery_loop(
        body=stepping_recovery(
            memory, returns_address=not signer_kind.is_rejected
        ),
        recovery_gas=fork.ecrecover_gas(recovered=True, address_warm=True),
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
        expected_output=0 if signer_kind.is_rejected else signer,
        access_list=[AccessList(address=signer, storage_keys=[])],
    )


@pytest.mark.repricing
@pytest.mark.valid_from("EIP8151")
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
    prefix_size = len(AccountCodeSpec.VOUCH_PREFIX)
    memory = RecoveryMemory(base=prefix_size)
    vouch_slot = Op.SHA3(0, memory.s_step, data_size=memory.s_step)
    # `PUSH1` even for a zero vouch, so both runs execute the same code.
    body = Op.TSTORE(vouch_slot, Op.PUSH1(vouch)) + stepping_recovery(
        memory, returns_address=bool(vouch)
    )
    code = recovery_loop(
        setup=Op.MSTORE(
            0, AccountCodeSpec.VOUCH_PREFIX, new_memory_size=prefix_size
        ),
        body=body,
        recovery_gas=fork.ecrecover_gas(recovered=True, address_warm=True),
        memory=memory,
    )
    # The snapshot plants the signer, holding this loop, at the first
    # account of the code's known-key range.
    signer = EOA(key=code_signer_base_key(bytes(code)))
    pre.expect_account_state(signer, code_prefix=bytes(code))

    signature, s_step = stepping_input(signer)
    benchmark_recovery(
        benchmark_test,
        pre,
        fork,
        gas_benchmark_value,
        code=code,
        input_at=lambda index: stepped(signature, s_step, index),
        s_step=s_step,
        expected_output=signer if vouch else 0,
        to=signer,
    )
