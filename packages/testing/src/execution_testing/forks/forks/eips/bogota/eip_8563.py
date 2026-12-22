"""
EIP-8563: Keccak-f[1600] Permutation Opcode.

Add an instruction that applies the Keccak-f[1600] permutation in place to
200 bytes of memory.

https://eips.ethereum.org/EIPS/eip-8563
"""

from dataclasses import replace
from typing import Callable, Dict, List

from execution_testing.vm import OpcodeBase, Opcodes

from ....base_fork import BaseFork
from ....gas_costs import GasCosts


class EIP8563(BaseFork):
    """EIP-8563 class."""

    @classmethod
    def gas_costs(cls) -> GasCosts:
        """Set the KECCAKF1600 gas cost."""
        return replace(
            super(EIP8563, cls).gas_costs(),
            OPCODE_KECCAKF1600_BASE=60,
        )

    @classmethod
    def opcode_gas_map(
        cls,
    ) -> Dict[OpcodeBase, int | Callable[[OpcodeBase], int]]:
        """Add the KECCAKF1600 opcode gas cost."""
        gas_costs = cls.gas_costs()
        memory_expansion_calculator = cls.memory_expansion_gas_calculator()
        base_map = super(EIP8563, cls).opcode_gas_map()
        return {
            **base_map,
            Opcodes.KECCAKF1600: cls._with_memory_expansion(
                gas_costs.OPCODE_KECCAKF1600_BASE,
                memory_expansion_calculator,
            ),
        }

    @classmethod
    def valid_opcodes(cls) -> List[Opcodes]:
        """Add KECCAKF1600 to valid opcodes."""
        return [
            Opcodes.KECCAKF1600,
        ] + super(EIP8563, cls).valid_opcodes()
