"""
The Bogota fork ([EIP-8081]) is the development fork after Amsterdam. EIPs
targeting it are prototyped on their own branches and land here once
accepted.

### Changes

- [EIP-7851: Code-Controlled EOA Delegation][EIP-7851]
- [EIP-8151: Account Code Restricted ecRecover][EIP-8151]
- [EIP-8565: VOUCH Instruction for ecRecover][EIP-8565]

### Releases

[EIP-8081]: https://eips.ethereum.org/EIPS/eip-8081
[EIP-7851]: https://eips.ethereum.org/EIPS/eip-7851
[EIP-8151]: https://eips.ethereum.org/EIPS/eip-8151
[EIP-8565]: https://eips.ethereum.org/EIPS/eip-8565
"""

from ethereum.fork_criteria import ForkCriteria, Unscheduled

FORK_CRITERIA: ForkCriteria = Unscheduled(order_index=4)
