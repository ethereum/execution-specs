"""
EIP-8565: VOUCH Instruction for ecRecover.

Add an instruction that writes to a vouch storage only the ecrecover
precompile reads. An account whose code makes ecrecover withhold its
address is returned for one signature while it holds a non-zero value
under the key derived from that signature.

https://eips.ethereum.org/EIPS/eip-8565
"""

from dataclasses import replace
from typing import Callable, Dict, List

from execution_testing.vm import OpcodeBase, Opcodes

from ....base_fork import BaseFork
from ....gas_costs import GasCosts


class EIP8565(BaseFork):
    """EIP-8565 class."""

    @classmethod
    def gas_costs(cls) -> GasCosts:
        """Set the VOUCH gas cost, which is that of TSTORE."""
        return replace(
            super(EIP8565, cls).gas_costs(),
            OPCODE_VOUCH=100,
        )

    @classmethod
    def opcode_gas_map(
        cls,
    ) -> Dict[OpcodeBase, int | Callable[[OpcodeBase], int]]:
        """Add the VOUCH opcode gas cost."""
        gas_costs = cls.gas_costs()
        base_map = super(EIP8565, cls).opcode_gas_map()
        return {
            **base_map,
            Opcodes.VOUCH: gas_costs.OPCODE_VOUCH,
        }

    @classmethod
    def valid_opcodes(cls) -> List[Opcodes]:
        """Add VOUCH to valid opcodes."""
        return [
            Opcodes.VOUCH,
        ] + super(EIP8565, cls).valid_opcodes()
