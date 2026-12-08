"""Delegation designations an account's code can hold."""

from enum import Enum, unique
from typing import Tuple

from execution_testing.base_types import Address, Bytes
from execution_testing.base_types.conversions import BytesConvertible

DELEGATED_CODE_LENGTH = 23
"""Length of a delegated account's code: the designation and an address."""


@unique
class DelegationDesignation(Bytes, Enum):
    """
    Prefix of the code of an account that delegates to another address.

    Each member is the prefix itself, so it compares and concatenates as
    bytes. `Fork.delegation_designations()` lists the members a fork
    recognizes.
    """

    ECDSA_ENABLED = b"\xef\x01\x00"
    """
    Designation set by an EIP-7702 authorization, which leaves the
    account's ECDSA key valid.
    """

    def __str__(self) -> str:
        """Return the member name, used as the parametrized test id."""
        return self.name.lower()

    def designate(self, address: Address) -> Bytes:
        """Return the code of an account delegating to `address`."""
        return Bytes(self + Address(address))

    @classmethod
    def from_code(
        cls, code: BytesConvertible
    ) -> Tuple["DelegationDesignation", Address] | None:
        """
        Return the designation and the delegate of `code`, or `None` when
        `code` does not delegate.
        """
        code = Bytes(code)
        if len(code) != DELEGATED_CODE_LENGTH:
            return None
        for designation in cls:
            if code.startswith(designation):
                return designation, Address(code[len(designation) :])
        return None
