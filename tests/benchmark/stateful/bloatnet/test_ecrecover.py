"""Benchmark ECRECOVER recovering signers that exist on-chain."""

from functools import cache
from typing import Any

import pytest
from execution_testing import (
    EOA,
    AccessList,
    Address,
    Alloc,
    AuthorizationTuple,
    BenchmarkTestFiller,
    Block,
    Bytes,
    Fork,
    Hash,
    IteratingBytecode,
    Op,
    While,
    keccak256,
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
    Benchmark ECRECOVER recovering a different existing signer on every
    call, cold or warmed by the access list.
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


S_OFFSET = EcrecoverInput.size() - Hash.byte_length
END_OFFSET = EcrecoverInput.size()
OUTPUT_OFFSET = END_OFFSET + Hash.byte_length


@cache
def keyless_signature(signer_kind: SignerKind) -> AuthorizationTuple:
    """
    Return the signature whose `s` starts the keyless signers of a kind.

    Signer `i` is whoever `(hash, v, r, s + i)` recovers to (Nick's
    method): nobody holds its key, yet its address is fixed. The hash is an
    EIP-7702 authorization's, so the tuple also recovers it.
    """
    signed = AuthorizationTuple(
        chain_id=0,
        address=Address(bytes(Op.JUMPDEST * Address.byte_length)),
        nonce=list(SignerKind).index(signer_kind),
        signer=EOA(key=keccak256(signer_kind.name.encode())),
    )
    return signed.model_copy(update={"s": 1})


@cache
def keyless_signer(signer_kind: SignerKind, index: int) -> Address:
    """Return the address that keyless signer `index` of a kind recovers to."""
    first = keyless_signature(signer_kind)
    signer = AuthorizationTuple(
        chain_id=first.chain_id,
        address=first.address,
        nonce=first.nonce,
        v=first.v,
        r=first.r,
        s=first.s + index,
    ).signer
    assert signer is not None
    return Address(signer, label=signer_kind.name.lower())


@pytest.mark.repricing
@pytest.mark.valid_from("Bogota")
# An absent signer is the `ecrecover` case of the compute benchmark.
@pytest.mark.parametrize(
    "signer_kind",
    [kind for kind in SignerKind if kind is not SignerKind.EMPTY_CODE_ABSENT],
)
@pytest.mark.parametrize(
    "address_warm",
    [pytest.param(False, id="cold"), pytest.param(True, id="warm")],
)
def test_ecrecover_success_keyless_signers(
    benchmark_test: BenchmarkTestFiller,
    pre: Alloc,
    fork: Fork,
    gas_benchmark_value: int,
    signer_kind: SignerKind,
    address_warm: bool,
    verified_accounts: dict,
) -> None:
    """
    Benchmark ECRECOVER recovering a different existing keyless signer on
    every call, stepping `s` instead of passing signatures as call data.
    """
    match signer_kind:
        case SignerKind.EMPTY_CODE_EXISTING:
            expectation = AccountExpectation()
        case SignerKind.EIP7702_DELEGATION:
            expectation = expected_delegation()
        case _:
            expectation = AccountExpectation(
                code_prefix=signer_kind.rejected_code(fork)
            )

    first = keyless_signature(signer_kind)
    msg_hash = first.rlp_signing_bytes().keccak256()

    # The call data holds the input with this transaction's first `s`,
    # then the `s` it stops at; the output word follows.
    setup = Op.CALLDATACOPY(
        Op.PUSH0,
        Op.PUSH0,
        Op.CALLDATASIZE,
        data_size=END_OFFSET + Hash.byte_length,
        new_memory_size=OUTPUT_OFFSET,
    ) + Op.MSTORE(
        OUTPUT_OFFSET,
        Op.PUSH0,
        old_memory_size=OUTPUT_OFFSET,
        new_memory_size=OUTPUT_OFFSET + Hash.byte_length,
    )
    # The success flag of the call moves `s` to the next signer.
    recovery = Op.MSTORE(
        S_OFFSET,
        Op.ADD(
            Op.MLOAD(S_OFFSET),
            Op.STATICCALL(
                gas=Op.GAS,
                address=EcrecoverSpec.ECRECOVER,
                args_offset=Op.PUSH0,
                args_size=EcrecoverInput.size(),
                ret_offset=OUTPUT_OFFSET,
                ret_size=Hash.byte_length,
                # gas accounting
                address_warm=True,
            ),
        ),
    )
    code = IteratingBytecode(
        setup=setup,
        iterating=While(
            body=recovery,
            condition=Op.GT(Op.MLOAD(END_OFFSET), Op.MLOAD(S_OFFSET)),
        ),
        iterating_subcall=fork.ecrecover_gas(
            recovered=True, address_warm=address_warm
        ),
    )

    def calldata(iteration_count: int, start_iteration: int) -> bytes:
        start = EcrecoverInput(
            msg_hash=int.from_bytes(msg_hash),
            v=int(first.v) + 27,
            r=int(first.r),
            s=int(first.s) + start_iteration,
        )
        end = int(first.s) + start_iteration + iteration_count
        return bytes(start) + end.to_bytes(Hash.byte_length, "big")

    def access_list(
        iteration_count: int, start_iteration: int
    ) -> list[AccessList]:
        return [
            AccessList(
                address=keyless_signer(signer_kind, index), storage_keys=[]
            )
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
        int.from_bytes(bytes(tx.data)[END_OFFSET:])
        - int.from_bytes(bytes(tx.data)[S_OFFSET:END_OFFSET])
        for tx in txs
    )
    register_target_range(
        pre,
        key=signer_kind,
        count=signer_count,
        expectation=expectation,
        address_of=lambda index: keyless_signer(signer_kind, index),
        verified_accounts=verified_accounts,
    )

    benchmark_test(
        pre=pre,
        post={},
        blocks=[Block(txs=txs)],
        target_opcode=Precompile.ECRECOVER,
        expected_benchmark_gas_used=sum(tx.gas_cost for tx in txs),
    )
