"""
EIP-8588: Disable Post-Quantum Material Registration.

From the first block at or after a fixed timestamp, the EIP-8483 registration
predeploys are disabled with one system call each before the transactions,
and their end-of-block system calls are no longer made.

https://eips.ethereum.org/EIPS/eip-8588
"""

from ....base_fork import BaseFork


class EIP8588(BaseFork):
    """EIP-8588 class."""

    pass
