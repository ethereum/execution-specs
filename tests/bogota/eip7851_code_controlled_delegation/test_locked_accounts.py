"""
Tests of accounts that an ECDSA-disabled delegation leaves without code
to run, which nothing can authorize again, under
[EIP-7851: Code-Controlled EOA Delegation](https://eips.ethereum.org/EIPS/eip-7851).

`SETSELFDELEGATE` can write such a delegation; these tests build the
account in the pre-state so that each pins one read path.
"""

from typing import Literal

import pytest
from execution_testing import (
    EOA,
    Account,
    Address,
    Alloc,
    AuthorizationTuple,
    DelegationDesignation,
    Fork,
    Frame,
    FrameOutcome,
    Op,
    RecipientType,
    StateTestFiller,
    Storage,
    Transaction,
    TransactionException,
    TransactionReceipt,
    TransactionType,
)

from ..eip8141_frame_transactions.spec import Spec as FrameSpec
from .spec import ref_spec_7851

REFERENCE_SPEC_GIT_PATH = ref_spec_7851.git_path
REFERENCE_SPEC_VERSION = ref_spec_7851.version

pytestmark = [
    pytest.mark.valid_from("EIP7851"),
    # A live network sets a delegation only through an authorization,
    # which cannot write the ECDSA-disabled designation.
    pytest.mark.execute(
        pytest.mark.skip(reason="Requires an ECDSA-disabled pre-state")
    ),
]

DELEGATING = ["delegated_account", "disabled_account", "the_account_itself"]
"""Delegates that hold a delegation of their own."""

CODELESS = ["key_only_account", "no_account"]
"""Delegates that hold no code."""

EVERY_DELEGATE = [*DELEGATING, *CODELESS, "precompile", "protocol_verifier"]
"""
Every kind of delegate without code to run. The key's rules never read
the delegate, so one precompile and one protocol verifier stand for all.
"""


def locked_account(pre: Alloc, delegate: Address | Literal["Self"]) -> EOA:
    """Return an account whose ECDSA-disabled delegation names `delegate`."""
    return pre.fund_eoa(
        delegation=delegate,
        delegation_designation=DelegationDesignation.ECDSA_DISABLED,
    )


@pytest.fixture
def sender(pre: Alloc, fork: Fork, delegate: str) -> EOA:
    """
    The locked account, whose delegation names the parametrized
    `delegate`. It signs the default typed transactions.
    """
    target: Address | Literal["Self"]
    if delegate == "delegated_account":
        target = pre.fund_eoa(
            delegation=pre.deploy_contract(code=Op.STOP),
            delegation_designation=DelegationDesignation.ECDSA_ENABLED,
        )
    elif delegate == "disabled_account":
        target = locked_account(pre, pre.deploy_contract(code=Op.STOP))
    elif delegate == "the_account_itself":
        target = "Self"
    elif delegate == "key_only_account":
        target = pre.fund_eoa()
    elif delegate == "no_account":
        target = pre.fund_eoa(amount=0)
    elif delegate == "precompile":
        target = fork.precompiles()[0]
    elif delegate == "protocol_verifier":
        target = fork.protocol_verifiers()[0]
    else:
        raise ValueError(delegate)
    return locked_account(pre, target)


def unchanged(pre: Alloc, account: EOA) -> Account:
    """Return the locked `account` as the pre-state holds it."""
    before = pre[account]
    assert before is not None
    return Account(code=before.code, nonce=before.nonce, storage={})


@pytest.mark.exception_test
@pytest.mark.parametrize("delegate", EVERY_DELEGATE)
@pytest.mark.with_all_typed_transactions(
    selector=lambda tx_type: tx_type != TransactionType.FRAME
)
def test_signs_no_transaction(
    state_test: StateTestFiller,
    pre: Alloc,
    sender: EOA,
    typed_transaction: Transaction,
) -> None:
    """Reject a transaction of any ECDSA-signed type the account signs."""
    recorder = pre.deploy_contract(code=Op.SSTORE(0, Op.CALLER))
    tx = typed_transaction.copy(
        to=recorder, error=TransactionException.SENDER_NOT_EOA
    )
    state_test(
        pre=pre,
        tx=tx,
        post={
            recorder: Account(storage={}),
            sender: unchanged(pre, sender),
        },
    )


@pytest.mark.parametrize("delegate", EVERY_DELEGATE)
@pytest.mark.parametrize("authorizes", ["a_delegation", "clearing_it"])
def test_authorizes_no_delegation(
    state_test: StateTestFiller, pre: Alloc, sender: EOA, authorizes: str
) -> None:
    """
    Skip an EIP-7702 authorization the account signs, also one that
    would clear its delegation.
    """
    other = pre.deploy_contract(code=Op.STOP)
    if authorizes == "a_delegation":
        address = other
    elif authorizes == "clearing_it":
        address = Address(0)
    else:
        raise ValueError(authorizes)
    tx = Transaction(
        sender=pre.fund_eoa(),
        to=other,
        authorization_list=[
            AuthorizationTuple(
                address=address, nonce=sender.nonce, signer=sender
            )
        ],
    )
    state_test(pre=pre, tx=tx, post={sender: unchanged(pre, sender)})


@pytest.mark.exception_test
@pytest.mark.parametrize("delegate", DELEGATING)
@pytest.mark.parametrize("account", ["sender", "payer"])
@pytest.mark.parametrize("proof", ["proven_signature", "no_proof"])
def test_approves_no_frame_transaction(
    state_test: StateTestFiller,
    pre: Alloc,
    sender: EOA,
    account: str,
    proof: str,
) -> None:
    """
    Reject a frame transaction the account is to approve as its sender
    or its payer, also when a proof frame proves its signature: its
    `VERIFY` frame follows the delegation, not the default code, and
    approves nothing. The EIP-8141 tests of target resolution cover the
    delegates without code.
    """
    locked = sender
    if proof == "proven_signature":
        proofs = [Frame.proof(locked)]
    elif proof == "no_proof":
        proofs = []
    else:
        raise ValueError(proof)
    if account == "sender":
        signer = locked
        frames = [*proofs, Frame.verify()]
    elif account == "payer":
        signer = pre.fund_eoa()
        frames = [
            Frame.proof(signer),
            *proofs,
            Frame.verify(flags=FrameSpec.APPROVE_EXECUTION),
            Frame.verify(flags=FrameSpec.APPROVE_PAYMENT, target=locked),
        ]
    else:
        raise ValueError(account)
    tx = Transaction(
        sender=signer,
        frames=frames,
        error=TransactionException.TYPE_6_INVALID_FRAME_EXECUTION,
    )
    state_test(pre=pre, tx=tx, post={locked: unchanged(pre, locked)})


@pytest.mark.parametrize("delegate", DELEGATING)
def test_a_transaction_halts_on_a_delegate_that_delegates(
    state_test: StateTestFiller, pre: Alloc, sender: EOA
) -> None:
    """
    Halt in a transaction to an account whose delegate holds a
    delegation of its own, which burns the transaction's gas.
    """
    given = 100_000
    tx = Transaction(
        sender=pre.fund_eoa(),
        to=sender,
        gas_limit=given,
        expected_receipt=TransactionReceipt(gas_used=given),
    )
    state_test(pre=pre, tx=tx, post={sender: unchanged(pre, sender)})


@pytest.mark.parametrize("delegate", DELEGATING)
def test_a_frame_halts_on_a_delegate_that_delegates(
    state_test: StateTestFiller, pre: Alloc, fork: Fork, sender: EOA
) -> None:
    """
    Halt in another account's `SENDER` frame at an account whose
    delegate holds a delegation of its own.
    """
    other = pre.fund_eoa()
    tx = Transaction(
        sender=other,
        frames=[
            Frame.proof(other),
            Frame.verify(),
            Frame.sender(
                target=sender,
                gas_limit=100_000,
                outcome=FrameOutcome.HALT,
                delegated=True,
            ),
        ],
    ).resolve_frames(fork, pin_total_gas=False)
    state_test(
        pre=pre,
        tx=tx,
        post={
            sender: unchanged(pre, sender),
            other: Account(nonce=1),
        },
    )


def call_runs_no_code(
    state_test: StateTestFiller,
    pre: Alloc,
    account: EOA,
    call_opcode: Op,
    succeeds: bool,
) -> None:
    """
    Fill a test in which `call_opcode` reaches the locked `account`,
    runs no code there, and succeeds or halts.
    """
    storage = Storage()
    caller = pre.deploy_contract(
        code=Op.SSTORE(
            storage.store_next(succeeds, "call succeeds"),
            # Not all the gas: a halt burns what the call was given.
            call_opcode(gas=100_000, address=account),
        )
        + Op.SSTORE(
            storage.store_next(0, "nothing returned"), Op.RETURNDATASIZE
        )
        + Op.SSTORE(storage.store_next(1, "reached"), 1)
    )
    tx = Transaction(sender=pre.fund_eoa(), to=caller)
    state_test(
        pre=pre,
        tx=tx,
        post={
            caller: Account(storage=storage),
            account: unchanged(pre, account),
        },
    )


@pytest.mark.with_all_call_opcodes
@pytest.mark.parametrize("delegate", DELEGATING)
def test_a_call_halts_on_a_delegate_that_delegates(
    state_test: StateTestFiller, pre: Alloc, sender: EOA, call_opcode: Op
) -> None:
    """
    Halt in a call to an account whose delegate holds a delegation of
    its own: a delegation is followed once, so the delegate's indicator
    runs as code and its first byte is invalid.
    """
    call_runs_no_code(state_test, pre, sender, call_opcode, succeeds=False)


@pytest.mark.with_all_call_opcodes
@pytest.mark.parametrize("delegate", CODELESS)
def test_a_call_runs_no_code(
    state_test: StateTestFiller, pre: Alloc, sender: EOA, call_opcode: Op
) -> None:
    """Succeed in a call to an account whose delegate holds no code."""
    call_runs_no_code(state_test, pre, sender, call_opcode, succeeds=True)


@pytest.mark.with_all_call_opcodes
@pytest.mark.with_all_precompiles
def test_a_call_runs_no_precompile(
    state_test: StateTestFiller,
    pre: Alloc,
    precompile: int,
    call_opcode: Op,
) -> None:
    """
    Succeed without running the precompile in a call to an account that
    delegates to it.
    """
    account = locked_account(pre, Address(precompile))
    call_runs_no_code(state_test, pre, account, call_opcode, succeeds=True)


@pytest.mark.with_all_precompiles
def test_a_transaction_runs_no_precompile(
    state_test: StateTestFiller, pre: Alloc, fork: Fork, precompile: int
) -> None:
    """
    Run no code for a transaction to an account that delegates to a
    precompile: it costs the intrinsic gas and the delegate's access.
    """
    account = locked_account(pre, Address(precompile))
    gas_used = fork.transaction_intrinsic_cost_calculator()(
        return_cost_deducted_prior_execution=True
    ) + fork.transaction_top_frame_execution_gas(
        recipient_type=RecipientType.DELEGATION_7702,
        # Precompiles are warm from the transaction's start.
        delegation_warm=True,
    )
    tx = Transaction(
        sender=pre.fund_eoa(),
        to=account,
        expected_receipt=TransactionReceipt(gas_used=gas_used),
    )
    state_test(pre=pre, tx=tx, post={account: unchanged(pre, account)})


@pytest.mark.with_all_call_opcodes
@pytest.mark.with_all_protocol_verifiers
def test_a_call_runs_no_protocol_verifier(
    state_test: StateTestFiller,
    pre: Alloc,
    protocol_verifier: Address,
    call_opcode: Op,
) -> None:
    """
    Succeed without running code in a call to an account that delegates
    to a protocol verifier.
    """
    account = locked_account(pre, protocol_verifier)
    call_runs_no_code(state_test, pre, account, call_opcode, succeeds=True)
