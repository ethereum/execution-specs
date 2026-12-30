"""
The Heze fork follows Amsterdam and lets validators and builders register
post-quantum material for the consensus layer.

### Changes

- [EIP-8483: Post-Quantum Material Registration][EIP-8483]

### Releases

[EIP-8483]: https://eips.ethereum.org/EIPS/eip-8483
"""

from ethereum.fork_criteria import ForkCriteria, Unscheduled

FORK_CRITERIA: ForkCriteria = Unscheduled(order_index=4)
