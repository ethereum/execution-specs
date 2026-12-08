"""
Tests of the fork transition that activates
[EIP-7851: Code-Controlled EOA Delegation](https://eips.ethereum.org/EIPS/eip-7851).
"""

import pytest
from execution_testing import (
    Account,
    Alloc,
    Block,
    BlockchainTestFiller,
    DelegationDesignation,
    Hash,
    Op,
    Transaction,
)

from .spec import ref_spec_7851

REFERENCE_SPEC_GIT_PATH = ref_spec_7851.git_path
REFERENCE_SPEC_VERSION = ref_spec_7851.version

pytestmark = pytest.mark.valid_at_transition_to("Bogota")

FORK_TIMESTAMP = 15_000
"""Timestamp at which the transition fork activates EIP-7851."""


def test_instruction_runs_from_the_fork_block(
    blockchain_test: BlockchainTestFiller, pre: Alloc
) -> None:
    """
    Halt on the instruction's opcode, which is not assigned, in the last
    block before the fork, and disable ECDSA with it in the first block
    of the fork.
    """
    wallet = pre.deploy_contract(
        code=Op.SETSELFDELEGATE(Op.CALLDATALOAD(0)) + Op.SSTORE(1, 1)
    )
    new_delegate = pre.deploy_contract(code=Op.STOP)
    before = pre.fund_eoa(delegation=wallet)
    after = pre.fund_eoa(delegation=wallet)
    relayer = pre.fund_eoa()
    data = Hash(new_delegate, left_padding=True)
    blockchain_test(
        pre=pre,
        blocks=[
            Block(
                timestamp=FORK_TIMESTAMP - 1,
                txs=[
                    Transaction(
                        sender=relayer, to=before, data=data, gas_limit=500_000
                    )
                ],
            ),
            Block(
                timestamp=FORK_TIMESTAMP,
                txs=[
                    Transaction(
                        sender=relayer, to=after, data=data, gas_limit=500_000
                    )
                ],
            ),
        ],
        post={
            before: Account(
                code=DelegationDesignation.ECDSA_ENABLED.designate(wallet),
                storage={},
            ),
            after: Account(
                code=DelegationDesignation.ECDSA_DISABLED.designate(
                    new_delegate
                ),
                storage={1: 1},
            ),
        },
    )
