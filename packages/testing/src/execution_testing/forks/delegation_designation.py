"""Delegation designations an account's code can hold."""

from enum import Enum, unique

from execution_testing.base_types import Address, Bytes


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

    ECDSA_DISABLED = b"\xef\x01\x01"
    """
    Designation set by EIP-7851's `SETSELFDELEGATE`, which disables the
    account's ECDSA key.
    """

    def __str__(self) -> str:
        """Return the member name, used as the parametrized test id."""
        return self.name.lower()

    def designate(self, address: Address) -> Bytes:
        """Return the code of an account delegating to `address`."""
        return Bytes(self + Address(address))
