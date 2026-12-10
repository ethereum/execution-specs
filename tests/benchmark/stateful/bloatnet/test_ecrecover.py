"""Benchmark ECRECOVER recovering signers that exist on-chain."""

from functools import cache

import pytest
from execution_testing import (
    EOA,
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
@pytest.mark.valid_from("Bogota")
# An absent signer is the `ecrecover` case of the compute benchmark.
@pytest.mark.parametrize(
    "signer_kind",
    [kind for kind in SignerKind if kind is not SignerKind.EMPTY_CODE_ABSENT],
)
def test_ecrecover_success_cold(
    benchmark_test: BenchmarkTestFiller,
    pre: Alloc,
    fork: Fork,
    gas_benchmark_value: int,
    signer_kind: SignerKind,
    verified_accounts: dict,
) -> None:
    """
    Benchmark ECRECOVER recovering a different existing signer on every
    call, so that every account code check reads a cold account.
    """
    match signer_kind:
        case SignerKind.EMPTY_CODE_EXISTING:
            base_key = SENDER_BASE_KEY
            expectation = AccountExpectation()
        case SignerKind.EIP7702_DELEGATION:
            base_key = DELEGATE_BASE_KEY
            expectation = expected_delegation()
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
            recovered=True, address_warm=False
        ),
    )

    def calldata(iteration_count: int, start_iteration: int) -> bytes:
        return b"".join(
            signature(base_key, index)
            for index in range(
                start_iteration, start_iteration + iteration_count
            )
        )

    txs = list(
        code.transactions_by_gas_limit(
            fork=fork,
            gas_limit=gas_benchmark_value,
            sender=pre.fund_eoa(),
            to=pre.deploy_contract(code=code),
            calldata=calldata,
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
