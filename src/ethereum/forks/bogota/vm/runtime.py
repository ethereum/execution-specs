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
from ethereum_types.numeric import U8, Uint, ulen

from .exceptions import InvalidParameter
from .instructions import Ops
from .stack import decode_pair, decode_single
from .validation import code_entry_point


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

    EIP-8024 forbids `JUMPDEST` and the `PUSH` opcodes as immediates, so the
    scan could leave those immediates alone before EIP-7979. `CALLDEST`
    (0xBB) is an allowed immediate, so now the scan skips a valid immediate
    as it skips `PUSH` data. An immediate in the forbidden range is not
    skipped: the instruction halts at runtime, and the byte keeps the
    meaning EIP-8024 gave it.

    Valid call destinations are the `CALLDEST` positions found by the same
    scan: a `CALLDEST` is both a valid call destination and a valid jump
    destination, so that a `JUMP` may enter a subroutine without pushing a
    return address.

    The scan begins at the code's entry point: immediately after the header
    of `MAGIC` code (EIP-8337), whose bytes are never instructions.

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
    pc = code_entry_point(code)

    while pc < ulen(code):
        try:
            current_opcode = Ops(code[pc])
        except ValueError:
            # Skip invalid opcodes, as they don't affect the jumpdest
            # analysis. Nevertheless, such invalid opcodes would be caught
            # and raised when the interpreter runs.
            pc += Uint(1)
            continue

        if current_opcode == Ops.JUMPDEST:
            valid_jump_destinations.add(pc)
        elif current_opcode == Ops.CALLDEST:
            valid_call_destinations.add(pc)
            valid_jump_destinations.add(pc)
        elif Ops.PUSH1.value <= current_opcode.value <= Ops.PUSH32.value:
            # If PUSH-N opcodes are encountered, skip the current opcode along
            # with the trailing data segment corresponding to the PUSH-N
            # opcodes.
            push_data_size = current_opcode.value - Ops.PUSH1.value + 1
            pc += Uint(push_data_size)
        elif current_opcode in (Ops.DUPN, Ops.SWAPN, Ops.EXCHANGE):
            # EIP-8024: a valid immediate is data, like PUSH data, and is
            # skipped; the decoders say which bytes are valid immediates.
            if pc + Uint(1) < ulen(code):
                immediate = U8(code[pc + Uint(1)])
                try:
                    if current_opcode == Ops.EXCHANGE:
                        decode_pair(immediate)
                    else:
                        decode_single(immediate)
                except InvalidParameter:
                    pass
                else:
                    pc += Uint(1)

        pc += Uint(1)

    return valid_jump_destinations, valid_call_destinations
