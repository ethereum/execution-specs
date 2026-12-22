"""
The Bogota fork ([EIP-8081]) is the development fork after Amsterdam. EIPs
targeting it are prototyped on their own branches and land here once
accepted.

### Changes

- [EIP-8141: Frame Transaction][EIP-8141]
- [EIP-8483: Post-Quantum Material Registration][EIP-8483]

### Releases

[EIP-8081]: https://eips.ethereum.org/EIPS/eip-8081
[EIP-8141]: https://eips.ethereum.org/EIPS/eip-8141
[EIP-8483]: https://eips.ethereum.org/EIPS/eip-8483
"""

from ethereum.fork_criteria import ForkCriteria, Unscheduled

FORK_CRITERIA: ForkCriteria = Unscheduled(order_index=4)
