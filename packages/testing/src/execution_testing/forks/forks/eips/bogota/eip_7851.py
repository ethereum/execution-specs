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

INDICATOR_LENGTH = 23
"""Length of a delegation indicator: a 3-byte prefix and an address."""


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
        is pending, and never for an account that is being created. The
        creation of that account deposits the indicator as its code, which
        the `indicator_deposited` metadata adds. Only a creation deposits
        an indicator, so that metadata implies `authority_being_created`.
        """
        gas_costs = cls.gas_costs()

        def setselfdelegate_gas(op: OpcodeBase) -> int:
            gas = gas_costs.OPCODE_SETSELFDELEGATE_ACCESS
            if not (
                op.metadata["indicator_unchanged"]
                or op.metadata["authority_being_created"]
                or op.metadata["indicator_deposited"]
            ):
                gas += gas_costs.OPCODE_SETSELFDELEGATE_WRITE
            if op.metadata["indicator_deposited"]:
                gas += cls._calculate_return_gas(
                    Opcodes.RETURN.with_metadata(
                        code_deposit_size=INDICATOR_LENGTH
                    ),
                    gas_costs,
                )
            return gas

        return {
            **super(EIP7851, cls).opcode_gas_map(),
            Opcodes.SETSELFDELEGATE: setselfdelegate_gas,
        }

    @classmethod
    def opcode_state_map(
        cls,
    ) -> Dict[OpcodeBase, int | Callable[[OpcodeBase], int]]:
        """
        Add the state gas of the indicator that a creation deposits, which
        the `indicator_deposited` metadata of SETSELFDELEGATE adds.
        """
        return {
            **super(EIP7851, cls).opcode_state_map(),
            Opcodes.SETSELFDELEGATE: lambda op: (
                cls.code_deposit_state_gas(code_size=INDICATOR_LENGTH)
                if op.metadata["indicator_deposited"]
                else 0
            ),
        }
