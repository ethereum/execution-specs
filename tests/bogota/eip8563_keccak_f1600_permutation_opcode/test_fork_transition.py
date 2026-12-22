"""
Tests for the activation of
[EIP-8563: Keccak-f[1600] Permutation Opcode](https://eips.ethereum.org/EIPS/eip-8563).
"""

import pytest
from execution_testing import (
    Account,
    Address,
    Alloc,
    Block,
    BlockchainTestFiller,
    Op,
    Storage,
    Transaction,
    keccak256,
)

from .helpers import COUNTING, LOAD_CALLDATA
from .spec import Spec, ref_spec_8563

REFERENCE_SPEC_GIT_PATH = ref_spec_8563.git_path
REFERENCE_SPEC_VERSION = ref_spec_8563.version

pytestmark = pytest.mark.valid_at_transition_to("EIP8563")

FORK_TIMESTAMP = 15_000


def test_keccakf1600_at_transition(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
) -> None:
    """
    Test that `KECCAKF1600` is an undefined instruction until the fork, and
    permutes memory from exactly the fork on.
    """
    size = Spec.STATE_SIZE
    sender = pre.fund_eoa()
    callee = pre.deploy_contract(
        LOAD_CALLDATA + Op.KECCAKF1600(0) + Op.RETURN(0, size)
    )

    blocks: list[Block] = []
    post: dict[Address, Account] = {}
    for timestamp in (FORK_TIMESTAMP - 1, FORK_TIMESTAMP, FORK_TIMESTAMP + 1):
        activated = timestamp >= FORK_TIMESTAMP
        # A failed call returns nothing, and leaves the state in memory.
        memory = COUNTING.permuted if activated else COUNTING.state

        storage = Storage()
        caller = pre.deploy_contract(
            LOAD_CALLDATA
            + Op.SSTORE(
                storage.store_next(activated, "call_success"),
                Op.CALL(address=callee, args_size=size, ret_size=size),
            )
            + Op.SSTORE(
                storage.store_next(keccak256(memory), "memory_hash"),
                Op.SHA3(0, size),
            ),
            storage=storage.canary(),
        )
        blocks.append(
            Block(
                timestamp=timestamp,
                txs=[
                    Transaction(to=caller, data=COUNTING.state, sender=sender)
                ],
            )
        )
        post[caller] = Account(storage=storage)

    blockchain_test(pre=pre, blocks=blocks, post=post)
