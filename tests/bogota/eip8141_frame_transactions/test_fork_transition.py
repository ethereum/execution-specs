"""
Tests for the EIP-8141 fork transition.

The expiry verifier is an ordinary contract that is part of the genesis
allocation in every EIP-8141 test, so EIP-8141's activation writes no
state. These tests cover the boundary itself: a frame transaction is
rejected in the last block before the fork, one carrying an expiry
frame executes in the block that activates it, and the protocol
verifier addresses become claim-only in that block.

The pre-fork blocks run under the `heze` spec module, which has no frame
transactions, and the post-fork blocks under `bogota`, so the transition
tool applies each side's own rules.
"""

from typing import List

import pytest
from _pytest.mark import ParameterSet
from execution_testing import (
    Account,
    Address,
    Alloc,
    BalAccountExpectation,
    Block,
    BlockAccessListExpectation,
    BlockchainTestFiller,
    Fork,
    Frame,
    Op,
    Transaction,
    TransactionException,
    keccak256,
)

from .helpers import (
    CALL_VALUE,
    expiry_verifier_gas,
)
from .proof_helpers import protocol_verifier_proof, signed_digest
from .spec import Spec, ref_spec_8141

REFERENCE_SPEC_GIT_PATH = ref_spec_8141.git_path
REFERENCE_SPEC_VERSION = ref_spec_8141.version

pytestmark = pytest.mark.valid_at_transition_to("Bogota")

FORK_TIMESTAMP = 15_000
"""Timestamp at which the transition fork activates EIP-8141."""

SLOT_EXECUTED = 0x01
"""Storage slot used by target contracts to record execution."""

SLOT_CALL_SUCCEEDED = 0x02
"""Storage slot a calling contract writes its call's result to."""

SLOT_BALANCE = 0x03
"""Storage slot a calling contract writes its callee's balance to."""

SLOT_CODE_HASH = 0x04
"""Storage slot a calling contract writes its callee's code hash to."""

VERIFIER_WITHOUT_CODE_CHANGE = BlockAccessListExpectation(
    account_expectations={
        Spec.EXPIRY_VERIFIER: BalAccountExpectation(code_changes=[]),
    }
)
"""
The verifier is in the block access list, reached by a transaction, and
records no code change.
"""


@pytest.mark.exception_test
def test_frame_transaction_before_the_fork(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
    fork: Fork,
) -> None:
    """
    Reject a frame transaction in the last block before the fork, and
    accept the same transaction in the block that activates it.
    """
    sender = pre.fund_eoa()
    target_code = Op.SSTORE(SLOT_EXECUTED, 1) + Op.STOP
    target = pre.deploy_contract(code=target_code)
    error = TransactionException.TYPE_6_TX_PRE_FORK
    # A frame transaction cannot be copied, so build it once per block.
    rejected, accepted = (
        Transaction(
            sender=sender,
            nonce=sender.nonce,
            frames=[
                Frame.verify(),
                Frame.sender(target=target, code=target_code),
            ],
            error=tx_error,
        ).resolve_frames(fork.transitions_to())
        for tx_error in (error, None)
    )

    blockchain_test(
        pre=pre,
        blocks=[
            Block(
                timestamp=FORK_TIMESTAMP - 1,
                txs=[rejected],
                exception=error,
            ),
            Block(timestamp=FORK_TIMESTAMP, txs=[accepted]),
        ],
        post={target: Account(storage={SLOT_EXECUTED: 1})},
    )


def test_expiry_frame_in_first_post_fork_block(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
    fork: Fork,
) -> None:
    """
    Execute an expiry verifier frame in the block that activates the fork.

    The verifier is already deployed before the fork, so a frame
    transaction carrying an expiry frame in the activation block finds
    the contract in place and executes. The block's access list shows
    the verifier as executed code, not as a code change.
    """
    sender = pre.fund_eoa()
    target_code = Op.SSTORE(SLOT_EXECUTED, 1) + Op.STOP
    target = pre.deploy_contract(code=target_code)
    # The frame transaction runs in a block past the transition.
    post_fork = fork.transitions_to()
    tx = Transaction(
        sender=sender,
        frames=[
            Frame.verify(),
            Frame.expiry(execution_gas=expiry_verifier_gas(post_fork)),
            Frame.sender(target=target, code=target_code),
        ],
    ).resolve_frames(post_fork)
    blocks = [
        Block(timestamp=FORK_TIMESTAMP - 1),
        Block(
            timestamp=FORK_TIMESTAMP,
            txs=[tx],
            expected_block_access_list=VERIFIER_WITHOUT_CODE_CHANGE,
        ),
    ]
    post = {
        target: Account(storage={SLOT_EXECUTED: 1}),
    }

    blockchain_test(pre=pre, blocks=blocks, post=post)


def protocol_verifiers_after_the_fork(fork: Fork) -> List[ParameterSet]:
    """Return the protocol verifiers of the fork transitioned to."""
    return [
        pytest.param(verifier, id=f"protocol_verifier_{verifier}")
        for verifier in fork.transitions_to().protocol_verifiers()
    ]


@pytest.mark.parametrize_by_fork(
    "protocol_verifier", protocol_verifiers_after_the_fork
)
def test_protocol_verifier_address_across_the_fork(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
    fork: Fork,
    protocol_verifier: Address,
) -> None:
    """
    Send value to a protocol verifier's address by `CALL` in the last
    block before the fork and in the block that activates it.

    Before the fork the address is an ordinary account and keeps the
    value. From the activation block on the call halts, although the
    account now exists, while a proof frame of the same block evaluates
    the verifier; the block's access list holds the address for the
    call, with no balance change.
    """
    post_fork = fork.transitions_to()

    caller_code = (
        Op.SSTORE(
            SLOT_CALL_SUCCEEDED,
            Op.CALL(gas=0, address=protocol_verifier, value=CALL_VALUE),
        )
        + Op.SSTORE(SLOT_BALANCE, Op.BALANCE(protocol_verifier))
        + Op.SSTORE(SLOT_CODE_HASH, Op.EXTCODEHASH(protocol_verifier))
    )
    caller_before = pre.deploy_contract(code=caller_code, balance=CALL_VALUE)
    caller_after = pre.deploy_contract(code=caller_code, balance=CALL_VALUE)

    sender = pre.fund_eoa()
    target_code = Op.SSTORE(SLOT_EXECUTED, 1) + Op.STOP
    target = pre.deploy_contract(code=target_code)
    frame_tx = Transaction(
        sender=sender,
        frames=[
            Frame.proof(sender),
            protocol_verifier_proof(
                protocol_verifier, sender, msg=signed_digest(protocol_verifier)
            ),
            Frame.verify(),
            Frame.sender(target=target, code=target_code),
        ],
    ).resolve_frames(post_fork)

    blocks = [
        Block(
            timestamp=FORK_TIMESTAMP - 1,
            txs=[Transaction(sender=pre.fund_eoa(), to=caller_before)],
        ),
        Block(
            timestamp=FORK_TIMESTAMP,
            txs=[
                frame_tx,
                Transaction(sender=pre.fund_eoa(), to=caller_after),
            ],
            expected_block_access_list=BlockAccessListExpectation(
                account_expectations={
                    protocol_verifier: BalAccountExpectation.empty(),
                }
            ),
        ),
    ]

    # The account the first call created has no code, whose hash a
    # contract reads as the hash of empty code.
    callee_state = {
        SLOT_BALANCE: CALL_VALUE,
        SLOT_CODE_HASH: keccak256(b""),
    }
    blockchain_test(
        pre=pre,
        blocks=blocks,
        post={
            caller_before: Account(
                balance=0,
                storage={SLOT_CALL_SUCCEEDED: 1, **callee_state},
            ),
            caller_after: Account(
                balance=CALL_VALUE,
                storage={SLOT_CALL_SUCCEEDED: 0, **callee_state},
            ),
            protocol_verifier: Account(balance=CALL_VALUE),
            target: Account(storage={SLOT_EXECUTED: 1}),
        },
    )
