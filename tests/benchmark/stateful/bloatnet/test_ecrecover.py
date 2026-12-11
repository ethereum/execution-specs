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
from tests.benchmark.helper.precompile import Precompile, SignerKind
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
