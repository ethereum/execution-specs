"""
Ethereum Virtual Machine (EVM) Runtime Operations.

.. contents:: Table of Contents
    :backlinks: none
    :local:

Introduction
------------

Runtime related operations used while executing EVM code.
"""

from typing import Set, Tuple

from ethereum_types.bytes import Bytes
from ethereum_types.numeric import Uint

from .instructions import Ops
from .validation import code_entry_point, instruction_positions


def get_valid_destinations(code: Bytes) -> Tuple[Set[Uint], Set[Uint]]:
    """
    Analyze the EVM code to obtain the sets of valid jump destinations and
    valid call destinations (EIP-7979), in a single pass.

    Valid jump destinations are defined as follows:
        * The jump destination is less than the length of the code.
        * The jump destination should have the `JUMPDEST` opcode (0x5B) or
          the `CALLDEST` opcode (0xBB, EIP-7979).
        * The jump destination shouldn't be part of the data corresponding to
          `PUSH-N` opcodes, nor the immediate of an EIP-8024 `DUPN`, `SWAPN`
          or `EXCHANGE`.

    Valid call destinations are the `CALLDEST` positions found by the same
    scan: a `CALLDEST` is both a valid call destination and a valid jump
    destination, so that a `JUMP` may enter a subroutine without pushing a
    return address.

    The scan is the validator's (`instruction_positions`), which also tells
    a valid EIP-8024 immediate from a forbidden one. It begins at the
    code's entry point: immediately after the header of `MAGIC` code
    (EIP-8337), whose bytes are never instructions.

    Note - Destinations are 0-indexed.

    Parameters
    ----------
    code :
        The EVM code which is to be executed.

    Returns
    -------
    valid_jump_destinations: `Set[Uint]`
        The set of valid jump destinations in the code.
    valid_call_destinations: `Set[Uint]`
        The set of valid call destinations in the code.

    """
    valid_jump_destinations = set()
    valid_call_destinations = set()

    for pc in instruction_positions(code, int(code_entry_point(code))):
        if code[pc] == Ops.JUMPDEST.value:
            valid_jump_destinations.add(Uint(pc))
        elif code[pc] == Ops.CALLDEST.value:
            valid_call_destinations.add(Uint(pc))
            valid_jump_destinations.add(Uint(pc))

    return valid_jump_destinations, valid_call_destinations
