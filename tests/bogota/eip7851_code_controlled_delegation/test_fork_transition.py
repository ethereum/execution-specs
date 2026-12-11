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
    Bytes,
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
    of the fork, where it ends the frame successfully.
    """
    wallet = pre.deploy_contract(
        code=Op.SSTORE(1, 1)
        + Op.SETSELFDELEGATE(Op.CALLDATALOAD(0))
        + Op.SSTORE(2, 1)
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


def test_the_disabled_indicator_delegates_from_the_fork_block(
    blockchain_test: BlockchainTestFiller, pre: Alloc
) -> None:
    """
    Halt in a call to an account holding `0xef0101 || wallet` before the
    fork, where its first byte is invalid, and run the wallet from the
    fork block, where it is a delegation.
    """
    wallet = pre.deploy_contract(code=Op.SSTORE(Op.NUMBER, 1))
    # Raw code, since no transaction before the fork can write it.
    account = pre.deploy_contract(
        code=Bytes(DelegationDesignation.ECDSA_DISABLED.designate(wallet))
    )
    # Stores 1 plus the call's success flag in the slot of its block.
    caller = pre.deploy_contract(
        code=Op.SSTORE(
            Op.NUMBER, Op.ADD(1, Op.CALL(gas=100_000, address=account))
        )
    )
    relayer = pre.fund_eoa()
    blockchain_test(
        pre=pre,
        blocks=[
            Block(
                timestamp=FORK_TIMESTAMP - 1,
                txs=[Transaction(sender=relayer, to=caller)],
            ),
            Block(
                timestamp=FORK_TIMESTAMP,
                txs=[Transaction(sender=relayer, to=caller)],
            ),
        ],
        post={
            caller: Account(storage={1: 1, 2: 2}),
            account: Account(storage={2: 1}),
        },
    )
