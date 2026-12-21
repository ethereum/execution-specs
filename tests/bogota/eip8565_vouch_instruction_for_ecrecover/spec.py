"""Defines EIP-8565 specification constants."""

from dataclasses import dataclass

from execution_testing import Address


@dataclass(frozen=True)
class ReferenceSpec:
    """Defines the reference spec version and git path."""

    git_path: str
    version: str


ref_spec_8565 = ReferenceSpec(
    "EIPS/eip-8565.md", "6b57c0b7d5246c5dd8d4affc0ddfe1b0f649018f"
)


class Spec:
    """
    Parameters from the EIP-8565 specification.

    The gas is read from the fork.
    """

    ECRECOVER = Address(0x01)
    VOUCH_OPCODE = 0xA5

    # Written out as the EIP gives it, so that the gas tests do not read
    # the number they check from the fork.
    VOUCH_GAS = 100

    # `keccak256(b"EIP-8151 vouch")`, the domain separator of the transient
    # storage vouch that hegota-devnet-0 ran. The EIP-8565 key has no
    # prefix; the tests use this one to show that it no longer vouches.
    DEVNET_0_VOUCH_PREFIX = bytes.fromhex(
        "0a49df071b52ad385cf3b868cfb9a22dcb15cf05316eb181a1c94a3b7ef68e19"
    )
