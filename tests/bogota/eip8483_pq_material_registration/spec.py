"""
Reference spec and constants for [EIP-8483: Post-Quantum Material
Registration][8483].

The parameters of the two predeploys, the fixed fee among them, live on the
framework's `ValidatorPQRegistrationRequest` and
`BuilderPQRegistrationRequest`.

[8483]: https://eips.ethereum.org/EIPS/eip-8483
"""

from dataclasses import dataclass

from execution_testing import LEANXMSS_VERIFIER_PREDEPLOY_ADDRESS, Address

__all__ = [
    "Spec",
    "ref_spec_8483",
]


@dataclass(frozen=True)
class ReferenceSpec:
    """Reference specification."""

    git_path: str
    version: str


# Blob SHA of `EIPS/eip-8483.md` at `ethereum/EIPs` `master` (`f34250ba`,
# `#12927`); the contract bytecodes and EIP-7997 addresses in this devnet-1
# branch come from `ethereum/sys-asm` `main` (`38c6ece0`) and
# `ethereum/lean-xmss` `main` (`627950c6`) while the EIP's bytecode appendix is
# still pending update.
ref_spec_8483 = ReferenceSpec(
    git_path="EIPS/eip-8483.md",
    version="f1e4538a1915bd6b356ba14f3c0c6ccdca6246e1",
)


class Spec:
    """Constants from EIP-8483 that the framework's request classes lack."""

    # While the inhibitor slot holds `INHIBITOR`, registrations revert. A
    # system call with calldata stores it, and the next one without clears it.
    INHIBITOR = 2**256 - 1
    # Standalone leanXMSS verifier called via STATICCALL by both queues.
    LEANXMSS_VERIFIER = Address(
        LEANXMSS_VERIFIER_PREDEPLOY_ADDRESS,
        label="LEANXMSS_VERIFIER_PREDEPLOY_ADDRESS",
    )
    # The caller of the system calls. The addresses next to it are ordinary.
    SYSTEM_ADDRESS = 0xFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFE
