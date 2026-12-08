"""
EIP-7851: Code-Controlled EOA Delegation.

Adds an instruction with which a delegated account sets its own
delegation and disables its ECDSA key.

https://eips.ethereum.org/EIPS/eip-7851
"""

from dataclasses import replace
from typing import Callable, Dict, List

from execution_testing.vm import OpcodeBase, Opcodes

from ....base_fork import BaseFork
from ....delegation_designation import DelegationDesignation
from ....gas_costs import GasCosts


class EIP7851(BaseFork):
    """EIP-7851 class."""

    @classmethod
    def valid_opcodes(cls) -> List[Opcodes]:
        """Add SETSELFDELEGATE."""
        return [Opcodes.SETSELFDELEGATE] + super(EIP7851, cls).valid_opcodes()

    @classmethod
    def delegation_designations(cls) -> List[DelegationDesignation]:
        """The designation that SETSELFDELEGATE sets is introduced."""
        return super(EIP7851, cls).delegation_designations() + [
            DelegationDesignation.ECDSA_DISABLED
        ]

    @classmethod
    def gas_costs(cls) -> GasCosts:
        """Add the SETSELFDELEGATE gas cost."""
        return replace(
            super(EIP7851, cls).gas_costs(), OPCODE_SETSELFDELEGATE=9_500
        )

    @classmethod
    def opcode_gas_map(
        cls,
    ) -> Dict[OpcodeBase, int | Callable[[OpcodeBase], int]]:
        """Add the SETSELFDELEGATE gas cost and its delegate access."""
        gas_costs = cls.gas_costs()
        return {
            **super(EIP7851, cls).opcode_gas_map(),
            Opcodes.SETSELFDELEGATE: cls._with_account_access(
                gas_costs.OPCODE_SETSELFDELEGATE, gas_costs
            ),
        }
