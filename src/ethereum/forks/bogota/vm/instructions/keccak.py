"""
Ethereum Virtual Machine (EVM) Keccak Instructions.

.. contents:: Table of Contents
    :backlinks: none
    :local:

Introduction
------------

Implementations of the EVM keccak instructions.
"""

from ethereum_types.numeric import U256, Uint

from ethereum.crypto.hash import keccak256
from ethereum.crypto.keccak import STATE_BYTES, keccak_f1600
from ethereum.utils.numeric import ceil32

from ...fork_types import ExecutionGas
from .. import Evm
from ..gas import GasCosts, calculate_gas_extend_memory, charge_gas
from ..memory import memory_read_bytes, memory_write
from ..stack import pop, push


def keccak(evm: Evm) -> None:
    """
    Pushes to the stack the Keccak-256 hash of a region of memory.

    This also expands the memory, in case the memory is insufficient to
    access the data's memory location.

    Parameters
    ----------
    evm :
        The current EVM frame.

    """
    # STACK
    memory_start_index = pop(evm.stack)
    size = pop(evm.stack)

    # GAS
    words = ceil32(Uint(size)) // Uint(32)
    word_gas_cost = ExecutionGas(GasCosts.OPCODE_KECCAK256_PER_WORD * words)
    extend_memory = calculate_gas_extend_memory(
        evm.memory, [(memory_start_index, size)]
    )
    charge_gas(
        evm,
        GasCosts.OPCODE_KECCAK256_BASE + word_gas_cost + extend_memory.cost,
    )

    # OPERATION
    evm.memory += b"\x00" * extend_memory.expand_by
    data = memory_read_bytes(evm.memory, memory_start_index, size)
    hashed = keccak256(data)

    push(evm.stack, U256.from_be_bytes(hashed))

    # PROGRAM COUNTER
    evm.pc += Uint(1)


def keccakf1600(evm: Evm) -> None:
    """
    Apply the Keccak-f[1600] permutation in place to a region of memory.

    The region has the fixed size of the permutation's state, and memory
    expands to hold it. See [`keccak_f1600`] for the permutation.

    [`keccak_f1600`]: ref:ethereum.crypto.keccak.keccak_f1600
    """
    # STACK
    memory_start_index = pop(evm.stack)

    # GAS
    size = U256(STATE_BYTES)
    extend_memory = calculate_gas_extend_memory(
        evm.memory, [(memory_start_index, size)]
    )
    charge_gas(evm, GasCosts.OPCODE_KECCAKF1600_BASE + extend_memory.cost)

    # OPERATION
    evm.memory += b"\x00" * extend_memory.expand_by
    state = memory_read_bytes(evm.memory, memory_start_index, size)
    memory_write(evm.memory, memory_start_index, keccak_f1600(state))

    # PROGRAM COUNTER
    evm.pc += Uint(1)
