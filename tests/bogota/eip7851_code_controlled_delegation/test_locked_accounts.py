"""
Tests of accounts that an ECDSA-disabled delegation leaves without code
to run, which nothing can authorize again, under
[EIP-7851: Code-Controlled EOA Delegation](https://eips.ethereum.org/EIPS/eip-7851).

`SETSELFDELEGATE` refuses every delegate here, so these accounts only
exist in a pre-state: they pin what a client does if one ever does.
"""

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
    Op,
    StateTestFiller,
    Storage,
    Transaction,
    TransactionException,
    TransactionType,
)

from .spec import ref_spec_7851

REFERENCE_SPEC_GIT_PATH = ref_spec_7851.git_path
REFERENCE_SPEC_VERSION = ref_spec_7851.version

pytestmark = [
    pytest.mark.valid_from("EIP7851"),
    pytest.mark.parametrize(
        "delegate",
        [
            "delegated_account",
            "disabled_account",
            "the_account_itself",
            "key_only_account",
            "no_account",
            "precompile",
            "protocol_verifier",
        ],
    ),
]

DISABLED = DelegationDesignation.ECDSA_DISABLED


@pytest.fixture
def sender(pre: Alloc, fork: Fork, delegate: str) -> EOA:
    """
    The locked account, whose ECDSA-disabled delegation names `delegate`.
    It signs the default typed transactions.
    """
    wallet = pre.deploy_contract(code=Op.SSTORE(1, 1))
    target: Address
    if delegate == "delegated_account":
        return pre.fund_eoa(
            delegation=pre.fund_eoa(delegation=wallet),
            delegation_designation=DISABLED,
        )
    elif delegate == "disabled_account":
        target = pre.fund_eoa(
            delegation=wallet, delegation_designation=DISABLED
        )
        return pre.fund_eoa(delegation=target, delegation_designation=DISABLED)
    elif delegate == "the_account_itself":
        return pre.fund_eoa(delegation="Self", delegation_designation=DISABLED)
    elif delegate == "key_only_account":
        target = pre.fund_eoa()
    elif delegate == "no_account":
        target = pre.fund_eoa(amount=0)
    elif delegate == "precompile":
        target = Address(fork.precompiles()[0])
    elif delegate == "protocol_verifier":
        target = Address(fork.protocol_verifiers()[0])
    else:
        raise ValueError(delegate)
    return pre.fund_eoa(delegation=target, delegation_designation=DISABLED)


def unchanged(pre: Alloc, sender: EOA) -> Account:
    """Return the locked account as the pre-state holds it."""
    before = pre[sender]
    assert before is not None
    return Account(code=before.code, nonce=before.nonce, storage={})


@pytest.mark.exception_test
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


@pytest.mark.parametrize("clear", [False, True])
def test_authorizes_no_delegation(
    state_test: StateTestFiller, pre: Alloc, sender: EOA, clear: bool
) -> None:
    """
    Skip an EIP-7702 authorization the account signs, also one that
    would clear its delegation.
    """
    other = pre.deploy_contract(code=Op.STOP)
    tx = Transaction(
        sender=pre.fund_eoa(),
        to=other,
        authorization_list=[
            AuthorizationTuple(
                address=0 if clear else other,
                nonce=sender.nonce,
                signer=sender,
            )
        ],
    )
    state_test(pre=pre, tx=tx, post={sender: unchanged(pre, sender)})


@pytest.mark.exception_test
def test_approves_no_frame_transaction(
    state_test: StateTestFiller, pre: Alloc, sender: EOA
) -> None:
    """
    Reject a frame transaction of the account although a proof frame
    proves its signature: its `VERIFY` frame follows the delegation,
    not the default code, and approves nothing.
    """
    tx = Transaction(
        sender=sender,
        frames=[Frame.proof(sender), Frame.verify()],
        error=TransactionException.TYPE_6_INVALID_FRAME_EXECUTION,
    )
    state_test(pre=pre, tx=tx, post={sender: unchanged(pre, sender)})


@pytest.mark.with_all_call_opcodes
def test_a_call_runs_no_code(
    state_test: StateTestFiller,
    pre: Alloc,
    sender: EOA,
    delegate: str,
    call_opcode: Op,
) -> None:
    """
    Run no code in a call to the account. The call succeeds when the
    delegate holds no code. It halts when the delegate holds a
    delegation of its own: a delegation is followed once, so the
    delegate's indicator runs as code and its first byte is invalid.
    """
    if delegate in (
        "delegated_account",
        "disabled_account",
        "the_account_itself",
    ):
        succeeds = 0
    elif delegate in (
        "key_only_account",
        "no_account",
        "precompile",
        "protocol_verifier",
    ):
        succeeds = 1
    else:
        raise ValueError(delegate)
    storage = Storage()
    caller = pre.deploy_contract(
        code=Op.SSTORE(
            storage.store_next(succeeds, "call succeeds"),
            # Not all the gas: a halt burns what the call was given.
            call_opcode(gas=100_000, address=sender),
        )
        + Op.SSTORE(
            storage.store_next(0, "nothing returned"), Op.RETURNDATASIZE
        )
    )
    tx = Transaction(sender=pre.fund_eoa(), to=caller)
    state_test(
        pre=pre,
        tx=tx,
        post={
            caller: Account(storage=storage),
            sender: unchanged(pre, sender),
        },
    )
