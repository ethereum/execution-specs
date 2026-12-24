"""
Value transfer tests for
[EIP-8141: Frame Transaction](https://eips.ethereum.org/EIPS/eip-8141).

Only `SENDER` frames carry value. A frame paying an account other than
the sender is charged the value transfer cost in the intrinsic cost,
covering the recipient balance write and the transfer log of
[EIP-7708]; a frame paying the sender itself is exempt and emits no
log.

[EIP-7708]: https://eips.ethereum.org/EIPS/eip-7708
"""

from typing import Dict, Tuple

import pytest
from execution_testing import (
    Account,
    Address,
    Alloc,
    BalAccountExpectation,
    BlockAccessListExpectation,
    Fork,
    Frame,
    FrameOutcome,
    Op,
    StateTestFiller,
    Transaction,
    TransactionLog,
)

from tests.amsterdam.eip7708_eth_transfer_logs.spec import transfer_log

from .helpers import floor_padding_code
from .spec import Spec, ref_spec_8141

REFERENCE_SPEC_GIT_PATH = ref_spec_8141.git_path
REFERENCE_SPEC_VERSION = ref_spec_8141.version

pytestmark = pytest.mark.valid_from("Bogota")

TRANSFER_VALUE = 10**15
"""Value the frame under test transfers."""


@pytest.mark.parametrize(
    "target_kind",
    [
        pytest.param("other", id="target_other_account"),
        pytest.param("self_explicit", id="target_sender_explicitly"),
        pytest.param("self_empty", id="target_sender_via_empty_target"),
    ],
)
def test_value_transfer(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    target_kind: str,
) -> None:
    """
    Transfer value from a `SENDER` frame, pinning the transaction's
    cost and the frame receipt's logs.

    A frame whose explicit target differs from the sender is charged
    the value transfer cost, and its receipt holds the EIP-7708 transfer
    log. A frame paying the sender itself, explicitly or through an
    empty target resolving to it, is exempt and emits no log.
    """
    sender = pre.fund_eoa()
    recipient = pre.fund_eoa(amount=1)

    if target_kind == "other":
        value_frame = Frame.sender(
            target=recipient,
            value=TRANSFER_VALUE,
            logs=[transfer_log(sender, recipient, TRANSFER_VALUE)],
        )
    elif target_kind == "self_explicit":
        # The sender seeds the warm set, so its own entry access is
        # warm.
        value_frame = Frame.sender(
            target=sender, value=TRANSFER_VALUE, warm=True, logs=[]
        )
    else:
        value_frame = Frame.sender(value=TRANSFER_VALUE, logs=[])

    frames = [Frame.proof(sender), Frame.verify(logs=[]), value_frame]
    # The value transfer cost is on the standard side only, so the pinned
    # gas shows whether it was charged only while the floor does not
    # bind. A worker burning the floor of the other frames keeps it so.
    worker_code = floor_padding_code(fork, frames)
    worker = pre.deploy_contract(code=worker_code)
    tx = Transaction(
        sender=sender,
        frames=[
            *frames,
            Frame.default(target=worker, code=worker_code, logs=[]),
        ],
    ).resolve_frames(fork)
    assert not tx.frame_settlement(fork).payer_floor_binds()

    post = {sender: Account(nonce=1)}
    if target_kind == "other":
        post[recipient] = Account(balance_change=TRANSFER_VALUE)

    state_test(pre=pre, tx=tx, post=post)


def test_transfer_log_precedes_target_logs(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
) -> None:
    """
    Test that a `SENDER` frame sending value to a contract that emits a
    log lists the EIP-7708 transfer log first in its receipt, then the
    contract's log.
    """
    sender = pre.fund_eoa()
    topic = 1
    target_code = Op.LOG1(0, 0, topic) + Op.STOP
    target = pre.deploy_contract(code=target_code)

    tx = Transaction(
        sender=sender,
        frames=[
            Frame.verify(),
            Frame.sender(
                target=target,
                value=TRANSFER_VALUE,
                code=target_code,
                logs=[
                    transfer_log(sender, target, TRANSFER_VALUE),
                    TransactionLog(address=target, topics=[topic]),
                ],
            ),
        ],
    ).resolve_frames(fork)

    state_test(
        pre=pre,
        tx=tx,
        post={
            sender: Account(nonce_change=1),
            target: Account(balance_change=TRANSFER_VALUE),
        },
    )


def transfer_exceeding_balance(
    pre: Alloc, fork: Fork, recipient: Address
) -> Tuple[Transaction, Dict[Address, Account]]:
    """
    Return a transaction whose `SENDER` frame sends `recipient` one wei
    more than the sender holds, with a sponsor paying, and its post-state.
    """
    sender = pre.fund_eoa(amount=TRANSFER_VALUE)
    payer = pre.fund_eoa()
    tx = Transaction(
        sender=sender,
        frames=[
            Frame.proof(sender),
            Frame.proof(payer),
            Frame.verify(flags=Spec.APPROVE_EXECUTION),
            Frame.verify(flags=Spec.APPROVE_PAYMENT, target=payer),
            Frame.sender(
                target=recipient,
                value=TRANSFER_VALUE + 1,
                outcome=FrameOutcome.REVERT,
            ),
        ],
    ).resolve_frames(fork, payer=payer)
    post = {
        sender: Account(nonce=1, balance_change=0),
        recipient: Account(balance_change=0),
    }
    return tx, post


@pytest.mark.parametrize(
    "recipient_delegated",
    [
        pytest.param(False, id="recipient_eoa"),
        pytest.param(True, id="recipient_delegated_eoa"),
    ],
)
@pytest.mark.with_all_delegation_designations
def test_value_transfer_exceeding_balance(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    recipient_delegated: bool,
) -> None:
    """
    Transfer more value than the sender holds, with a sponsor paying.

    The balance check happens after the target's access is charged, so
    the reverting frame's receipt reports that access rather than
    nothing. A delegated recipient's designation is resolved only when
    the frame is dispatched, after the balance check, so the failed
    frame neither pays for nor reads the delegate. A sponsor pays the
    gas, keeping the shortfall a property of the sender's balance
    alone, and a `SENDER` frame's failure leaves the transaction valid.
    """
    bal_accounts: Dict[Address, BalAccountExpectation | None] = {}
    if recipient_delegated:
        delegate = pre.deploy_contract(code=Op.STOP)
        recipient = pre.fund_eoa(amount=1, delegation=delegate)
        bal_accounts[delegate] = None
    else:
        recipient = pre.fund_eoa(amount=1)
    bal_accounts[recipient] = BalAccountExpectation.empty()
    tx, post = transfer_exceeding_balance(pre, fork, recipient)
    state_test(
        pre=pre,
        tx=tx,
        post=post,
        expected_block_access_list=BlockAccessListExpectation(
            account_expectations=bal_accounts
        ),
    )


@pytest.mark.parametrize(
    "shortfall",
    [
        pytest.param(0, id="whole_balance"),
        pytest.param(1, id="one_wei_short"),
    ],
)
@pytest.mark.parametrize(
    "explicit_target",
    [
        pytest.param(False, id="empty_target"),
        pytest.param(True, id="sender_as_target"),
    ],
)
def test_self_transfer_balance_check(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    explicit_target: bool,
    shortfall: int,
) -> None:
    """
    Test that a `SENDER` frame sending the sender its whole balance, to
    itself, succeeds without a transfer log, and one wei more reverts on
    the balance check, although the transfer would leave every balance
    unchanged.
    """
    # A sponsor pays, so the sender's balance alone sets the shortfall.
    sender_balance = 1
    sender = pre.fund_eoa(amount=sender_balance)
    payer = pre.fund_eoa()

    tx = Transaction(
        sender=sender,
        frames=[
            Frame.proof(sender),
            Frame.proof(payer),
            Frame.verify(flags=Spec.APPROVE_EXECUTION),
            Frame.verify(flags=Spec.APPROVE_PAYMENT, target=payer),
            Frame.sender(
                target=sender if explicit_target else None,
                value=sender_balance + shortfall,
                outcome=FrameOutcome.REVERT
                if shortfall
                else FrameOutcome.SUCCESS,
                logs=[],
            ),
        ],
    ).resolve_frames(fork, payer=payer)

    state_test(
        pre=pre,
        tx=tx,
        post={sender: Account(nonce_change=1, balance_change=0)},
    )


@pytest.mark.with_all_precompiles
@pytest.mark.with_all_delegation_designations
def test_value_transfer_exceeding_balance_to_precompile_delegate(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    precompile: int,
) -> None:
    """
    Transfer more value than the sender holds to an account delegated to
    a precompile.

    A precompile is always warm, so a client that reads the delegate on
    the failed transfer pays nothing for it, and only the block access
    list, which must not list the precompile, shows the read.
    """
    recipient = pre.fund_eoa(amount=1, delegation=Address(precompile))
    tx, post = transfer_exceeding_balance(pre, fork, recipient)
    state_test(
        pre=pre,
        tx=tx,
        post=post,
        expected_block_access_list=BlockAccessListExpectation(
            account_expectations={
                recipient: BalAccountExpectation.empty(),
                Address(precompile): None,
            }
        ),
    )


@pytest.mark.with_all_protocol_verifiers
@pytest.mark.parametrize(
    "affordable",
    [
        pytest.param(True, id="affordable"),
        pytest.param(False, id="exceeding_balance"),
    ],
)
def test_value_transfer_to_protocol_verifier(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    protocol_verifier: Address,
    affordable: bool,
) -> None:
    """
    Transfer value to a protocol verifier from a `SENDER` frame, with a
    sponsor paying.

    A protocol verifier is claim-only, so the frame halts and forfeits
    its whole budget, and the value stays with the sender. The balance
    check comes first: a value the sender cannot cover reverts the frame
    for its target's access alone, as it does for any other target.
    """
    sender = pre.fund_eoa(amount=TRANSFER_VALUE)
    payer = pre.fund_eoa()

    tx = Transaction(
        sender=sender,
        frames=[
            Frame.proof(sender),
            Frame.proof(payer),
            Frame.verify(flags=Spec.APPROVE_EXECUTION),
            Frame.verify(flags=Spec.APPROVE_PAYMENT, target=payer),
            Frame.sender(
                target=protocol_verifier,
                value=TRANSFER_VALUE if affordable else TRANSFER_VALUE + 1,
                outcome=FrameOutcome.HALT
                if affordable
                else FrameOutcome.REVERT,
            ),
        ],
    ).resolve_frames(fork, payer=payer)

    state_test(
        pre=pre,
        tx=tx,
        post={
            sender: Account(nonce=1, balance=TRANSFER_VALUE),
            protocol_verifier: Account.NONEXISTENT,
        },
        expected_block_access_list=BlockAccessListExpectation(
            account_expectations={
                protocol_verifier: BalAccountExpectation.empty(),
            }
        ),
    )
