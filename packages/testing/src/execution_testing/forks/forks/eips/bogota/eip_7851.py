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
        """
        Add the SETSELFDELEGATE costs, which EIP-7851 defines as EIP-8038's
        warm access and account write.
        """
        parent = super(EIP7851, cls).gas_costs()
        return replace(
            parent,
            OPCODE_SETSELFDELEGATE_ACCESS=parent.WARM_ACCESS,
            OPCODE_SETSELFDELEGATE_WRITE=parent.ACCOUNT_WRITE,
        )

    @classmethod
    def opcode_gas_map(
        cls,
    ) -> Dict[OpcodeBase, int | Callable[[OpcodeBase], int]]:
        """
        Add the SETSELFDELEGATE gas cost, whose write is charged only when
        the indicator differs from the pending one, or from the code if none
        is pending.
        """
        gas_costs = cls.gas_costs()
        return {
            **super(EIP7851, cls).opcode_gas_map(),
            Opcodes.SETSELFDELEGATE: lambda op: (
                gas_costs.OPCODE_SETSELFDELEGATE_ACCESS
                + (
                    0
                    if op.metadata["indicator_unchanged"]
                    else gas_costs.OPCODE_SETSELFDELEGATE_WRITE
                )
            ),
        }
