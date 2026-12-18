"""Recovery loops shared by the ECRECOVER benchmarks."""

from dataclasses import dataclass, replace
from typing import Any, Callable

from execution_testing import (
    EOA,
    Address,
    Alloc,
    BenchmarkTestFiller,
    Block,
    Bytecode,
    Bytes,
    Fork,
    Hash,
    IteratingBytecode,
    Op,
    While,
)

from tests.benchmark.helper.precompile import Precompile
from tests.frontier.precompiles.spec import EcrecoverInput
from tests.frontier.precompiles.spec import Spec as EcrecoverSpec

DIGEST = Bytes(b"ecrecover benchmark").keccak256()
"""Message hash that every signer signs."""


@dataclass(frozen=True)
class RecoveryMemory:
    """
    Memory of a recovery loop from `base`: the input, the step added to its
    `s`, the hash that ends the loop, the output the last call must leave,
    and the output.
    """

    base: int = 0

    @property
    def s(self) -> int:
        """Return the offset of the input's `s`."""
        return self.base + EcrecoverInput.size() - 32

    @property
    def s_step(self) -> int:
        """Return the offset of the step added to `s` after each call."""
        return self.base + EcrecoverInput.size()

    @property
    def end_hash(self) -> int:
        """Return the offset of the hash that ends the loop."""
        return self.s_step + 32

    @property
    def expected_output(self) -> int:
        """Return the offset of the output the last call must leave."""
        return self.s_step + 64

    @property
    def output(self) -> int:
        """Return the offset of the output."""
        return self.s_step + 96

    @property
    def end(self) -> int:
        """Return the size of memory."""
        return self.output + 32


def recovery_call(
    memory: RecoveryMemory, *, gas: int | Op = Op.GAS
) -> Bytecode:
    """Return a call to ECRECOVER on the input in `memory`."""
    return Op.STATICCALL(
        gas=gas,
        address=EcrecoverSpec.ECRECOVER,
        args_offset=memory.base,
        args_size=EcrecoverInput.size(),
        ret_offset=memory.output,
        ret_size=32,
        # gas accounting
        address_warm=True,
    )


def step_hash(memory: RecoveryMemory, increment: Bytecode) -> Bytecode:
    """Return code that adds `increment` to the input's hash."""
    return Op.MSTORE(memory.base, Op.ADD(Op.MLOAD(memory.base), increment))


def recovery(memory: RecoveryMemory, *, returns_address: bool) -> Bytecode:
    """
    Recover the input in `memory`, then move its hash on only if the call
    returned an address or nothing, as `returns_address` says, so any other
    call keeps the loop running until the transaction runs out of gas.
    """
    return Op.POP(recovery_call(memory)) + step_hash(
        memory, Op.EQ(Op.RETURNDATASIZE, 32 if returns_address else 0)
    )


def stepping_recovery(
    memory: RecoveryMemory, *, returns_address: bool
) -> Bytecode:
    """
    Recover the input in `memory`, then step it to the next signature by
    the same signer.
    """
    return recovery(memory, returns_address=returns_address) + Op.MSTORE(
        memory.s,
        Op.ADDMOD(
            Op.MLOAD(memory.s),
            Op.MLOAD(memory.s_step),
            EcrecoverSpec.SECP256K1N,
        ),
    )


def recovery_loop(
    *,
    body: Bytecode,
    recovery_gas: int,
    memory: RecoveryMemory,
    setup: Bytecode | None = None,
    check: Bytecode | None = None,
) -> IteratingBytecode:
    """
    Return code that copies its call data to `memory`, runs `body`
    until the input's hash reaches the end hash, then halts unless `check`
    holds, by default that the output is the expected one.
    """
    if setup is None:
        setup = Bytecode()
    if check is None:
        check = Op.EQ(
            Op.MLOAD(memory.output), Op.MLOAD(memory.expected_output)
        )
    # One word past the call data, so the output starts out zero.
    copy_size = memory.end - memory.base
    return IteratingBytecode(
        setup=setup
        + Op.CALLDATACOPY(
            memory.base,
            0,
            copy_size,
            data_size=copy_size,
            old_memory_size=memory.base,
            new_memory_size=memory.end,
        ),
        iterating=While(
            body=body,
            condition=Op.GT(Op.MLOAD(memory.end_hash), Op.MLOAD(memory.base)),
        ),
        iterating_subcall=recovery_gas,
        # Jump over `INVALID` when the check holds: every opcode on that path
        # is charged, so the cleanup costs the same each time.
        cleanup=Op.JUMPI(Op.ADD(Op.PC, 4), check) + Op.INVALID + Op.JUMPDEST,
    )


def benchmark_recovery(
    benchmark_test: BenchmarkTestFiller,
    pre: Alloc,
    fork: Fork,
    gas_benchmark_value: int,
    *,
    code: IteratingBytecode,
    input_at: Callable[[int], EcrecoverInput],
    s_step: int = 0,
    expected_output: Address | int = 0,
    to: Address | None = None,
    **tx_kwargs: Any,
) -> None:
    """
    Fill the block with transactions running `code`, each starting at the
    input where the previous one stopped, and expect their exact gas.
    """

    def calldata(iteration_count: int, start_iteration: int) -> bytes:
        first = input_at(start_iteration)
        return (
            bytes(first)
            + Hash(s_step)
            + Hash(first.msg_hash + iteration_count)
            + Hash(expected_output, left_padding=True)
        )

    if to is None:
        to = pre.deploy_contract(code=code)
    txs = list(
        code.transactions_by_gas_limit(
            fork=fork,
            gas_limit=gas_benchmark_value,
            sender=pre.fund_eoa(),
            to=to,
            calldata=calldata,
            **tx_kwargs,
        )
    )
    # A transaction that replayed another's inputs would fill all the same.
    first_inputs = {bytes(tx.data)[: EcrecoverInput.size()] for tx in txs}
    assert len(first_inputs) == len(txs)
    benchmark_test(
        pre=pre,
        post={},
        blocks=[Block(txs=txs)],
        target_opcode=Precompile.ECRECOVER,
        expected_benchmark_gas_used=sum(tx.gas_cost for tx in txs),
    )


def stepping_input(
    signer: EOA, *, at_infinity: bool = False
) -> tuple[EcrecoverInput, int]:
    """
    Return a signature by `signer`, and the step that keeps it a signature
    by `signer` when added to `s` as the hash grows by one.

    With `at_infinity`, every recovery instead runs to its end and yields
    the point at infinity.
    """
    order = EcrecoverSpec.SECP256K1N
    # With the nonce fixed, `s = (hash + r * key) / nonce`, so `s` grows by
    # the nonce's inverse per hash increment and recovery keeps `key`.
    signature = EcrecoverInput.signed(signer, DIGEST)
    assert signer.key is not None
    key = int.from_bytes(signer.key)
    s_step = (
        signature.s
        * pow(signature.msg_hash + signature.r * key, -1, order)
        % order
    )
    if at_infinity:
        # Recovery yields `(s * R - hash * G) / r` with `R = nonce * G`,
        # which is the point at infinity when `s = hash / nonce`.
        signature = replace(signature, s=signature.msg_hash * s_step % order)
    return signature, s_step


def stepped(
    signature: EcrecoverInput, s_step: int, index: int
) -> EcrecoverInput:
    """Return the input that `stepping_recovery` reaches by call `index`."""
    return replace(
        signature,
        msg_hash=signature.msg_hash + index,
        s=(signature.s + index * s_step) % EcrecoverSpec.SECP256K1N,
    )
