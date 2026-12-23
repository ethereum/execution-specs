"""
The Heze fork is a development fork after Amsterdam. It carries no protocol
changes yet.

### Changes

None yet.

### Releases
"""

from ethereum.fork_criteria import ForkCriteria, Unscheduled

FORK_CRITERIA: ForkCriteria = Unscheduled(order_index=4)
