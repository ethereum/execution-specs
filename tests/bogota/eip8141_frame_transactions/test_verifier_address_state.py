"""
Tests of the state at a protocol verifier's address in
[EIP-8141: Frame Transaction](https://eips.ethereum.org/EIPS/eip-8141).

A protocol verifier is an address, not an account: a proof frame
evaluates it natively, reading no state, and every message call to it
halts. Whatever the state holds at the address plays no part in either:
value can still reach it without a message call, and code placed there
never runs.
"""

from typing import Any

import pytest
from execution_testing import (
    Account,
    Address,
    Alloc,
    BalAccountExpectation,
    BalBalanceChange,
    Block,
    BlockAccessListExpectation,
    BlockchainTestFiller,
    Bytes,
    DelegationDesignation,
    Environment,
    Fork,
    Frame,
    Op,
    StateTestFiller,
    Storage,
    Transaction,
    TransactionException,
    TransactionReceipt,
)

from .helpers import APPROVE_ALL, BASE_FEE, PRIORITY_FEE
from .proof_helpers import DIGEST, P256_SIGNER, protocol_verifier_proof
from .spec import Spec, ref_spec_8141

REFERENCE_SPEC_GIT_PATH = ref_spec_8141.git_path
REFERENCE_SPEC_VERSION = ref_spec_8141.version

pytestmark = pytest.mark.valid_from("Bogota")

VERIFIER_BALANCE = 5
"""Wei a test puts at a protocol verifier's address."""


def digest_proof(
    pre: Alloc, protocol_verifier: Address, **overrides: Any
) -> Frame:
    """
    Return a proof frame for a claim over `DIGEST` which
    `protocol_verifier` accepts.
    """
    return protocol_verifier_proof(
        protocol_verifier, pre.fund_eoa(amount=0), msg=DIGEST, **overrides
    )


@pytest.mark.with_all_protocol_verifiers
def test_selfdestruct_to_verifier(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
    fork: Fork,
    protocol_verifier: Address,
) -> None:
    """
    Name a protocol verifier as the beneficiary of a `SELFDESTRUCT`,
    then evaluate that verifier in a proof frame in the next block.

    A `SELFDESTRUCT` makes no message call, so it does not halt: it
    pays the cold access to the verifier and the creation of its
    account, and the balance arrives. The balance does not disturb the
    verifier's evaluation. The `SELFDESTRUCT` runs in a legacy
    transaction, since a frame transaction does not admit it.
    """
    code = Op.SELFDESTRUCT(
        address=protocol_verifier, address_warm=False, account_new=True
    )
    destructed = pre.deploy_contract(code=code, balance=VERIFIER_BALANCE)
    sender = pre.fund_eoa()

    destructing_tx = Transaction(
        sender=sender,
        to=destructed,
        expected_receipt=TransactionReceipt(
            cumulative_gas_used=fork.transaction_intrinsic_cost_calculator()()
            + code.gas_cost(fork)
        ),
    )
    proving_tx = Transaction(
        sender=sender,
        nonce=1,
        frames=[
            Frame.proof(sender),
            digest_proof(pre, protocol_verifier),
            Frame.verify(),
        ],
    ).resolve_frames(fork)

    blockchain_test(
        pre=pre,
        # A block each, so that each receipt's cumulative gas is the
        # transaction's own.
        blocks=[Block(txs=[destructing_tx]), Block(txs=[proving_tx])],
        post={
            sender: Account(nonce=2),
            destructed: Account(balance=0),
            protocol_verifier: Account(balance=VERIFIER_BALANCE),
        },
    )


@pytest.mark.with_all_protocol_verifiers
@pytest.mark.parametrize(
    "priority_fee",
    [
        pytest.param(PRIORITY_FEE, id="tip"),
        pytest.param(0, id="no_tip"),
    ],
)
def test_verifier_as_coinbase_of_its_proof(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    protocol_verifier: Address,
    priority_fee: int,
) -> None:
    """
    Evaluate a protocol verifier in a proof frame of a block whose
    coinbase is that verifier.

    The evaluation adds nothing to the block access list, but the
    coinbase is in it as the fee recipient, tip or no tip, and a tip
    is credited to the verifier's address.
    """
    sender = pre.fund_eoa()
    tx = Transaction(
        sender=sender,
        max_priority_fee_per_gas=priority_fee,
        frames=[
            Frame.proof(sender),
            digest_proof(pre, protocol_verifier),
            Frame.verify(),
        ],
    ).resolve_frames(fork)
    tip = priority_fee * tx.frame_settlement(fork).payer_gas_used()

    state_test(
        env=Environment(
            fee_recipient=protocol_verifier, base_fee_per_gas=BASE_FEE
        ),
        pre=pre,
        tx=tx,
        post={
            sender: Account(nonce=1),
            protocol_verifier: (
                Account(balance=tip) if tip else Account.NONEXISTENT
            ),
        },
        expected_block_access_list=BlockAccessListExpectation(
            account_expectations={
                protocol_verifier: (
                    BalAccountExpectation(
                        balance_changes=[
                            BalBalanceChange(
                                block_access_index=1, post_balance=tip
                            )
                        ]
                    )
                    if tip
                    else BalAccountExpectation.empty()
                )
            }
        ),
    )


# Code at a protocol verifier's address cannot be deployed on a live
# chain: it is placed in the pre-state.
@pytest.mark.pre_alloc_mutable
@pytest.mark.with_all_protocol_verifiers
@pytest.mark.parametrize(
    "valid",
    [
        pytest.param(True, id="valid_proof_rejecting_code"),
        pytest.param(
            False,
            id="invalid_proof_accepting_code",
            marks=pytest.mark.exception_test,
        ),
    ],
)
def test_proof_frame_ignores_code_at_verifier(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    protocol_verifier: Address,
    valid: bool,
) -> None:
    """
    Evaluate a protocol verifier whose address holds code and a balance:
    the proof alone decides the claim. A valid proof holds although the
    code would reject it as a contract verifier, an invalid proof fails
    although the code would accept it, and the account is not read.
    """
    pre.deploy_contract(
        address=protocol_verifier,
        code=Op.REVERT(0, 0) if valid else Op.STOP,
        balance=VERIFIER_BALANCE,
    )
    sender = pre.fund_eoa()
    proof = digest_proof(pre, protocol_verifier)
    if not valid:
        proof.data = Bytes(proof.data[:-1] + bytes([proof.data[-1] ^ 1]))

    tx = Transaction(
        sender=sender,
        frames=[Frame.proof(sender), proof, Frame.verify()],
        error=(
            None
            if valid
            else TransactionException.TYPE_6_INVALID_FRAME_EXECUTION
        ),
    ).resolve_frames(fork)

    state_test(
        pre=pre,
        tx=tx,
        post={sender: Account(nonce=1 if valid else 0)},
        expected_block_access_list=(
            BlockAccessListExpectation(
                account_expectations={protocol_verifier: None}
            )
            if valid
            else None
        ),
    )


@pytest.mark.pre_alloc_mutable
@pytest.mark.with_all_protocol_verifiers
@pytest.mark.with_all_call_opcodes
def test_call_ignores_code_at_verifier(
    state_test: StateTestFiller,
    pre: Alloc,
    protocol_verifier: Address,
    call_opcode: Op,
) -> None:
    """
    Call a protocol verifier whose address holds code: the call still
    fails and the code does not run, although the account is an
    ordinary one to `EXTCODESIZE`.
    """
    verifier_code = Op.MSTORE(0, 1) + Op.RETURN(0, 32)
    pre.deploy_contract(address=protocol_verifier, code=verifier_code)

    storage = Storage()
    code = (
        Op.SSTORE(
            storage.store_next(0, "call result"),
            call_opcode(gas=Op.GAS, address=protocol_verifier),
        )
        + Op.SSTORE(
            storage.store_next(0, "return data size"), Op.RETURNDATASIZE
        )
        + Op.SSTORE(
            storage.store_next(len(verifier_code), "code size"),
            Op.EXTCODESIZE(protocol_verifier),
        )
    )
    caller = pre.deploy_contract(code=code, storage=storage.canary())

    state_test(
        pre=pre,
        tx=Transaction(sender=pre.fund_eoa(), to=caller),
        post={caller: Account(storage=storage)},
    )


@pytest.mark.pre_alloc_mutable
@pytest.mark.with_all_protocol_verifiers
@pytest.mark.with_all_call_opcodes
@pytest.mark.with_all_delegation_designations
def test_call_ignores_delegation_at_verifier(
    state_test: StateTestFiller,
    pre: Alloc,
    protocol_verifier: Address,
    delegation_designation: DelegationDesignation,
    call_opcode: Op,
) -> None:
    """
    Call a protocol verifier whose address holds a delegation indicator:
    the delegation is not followed, so the call still fails, and the
    delegate neither runs nor is accessed.
    """
    delegate = pre.deploy_contract(code=Op.MSTORE(0, 1) + Op.RETURN(0, 32))
    pre.deploy_contract(
        address=protocol_verifier,
        code=delegation_designation.designate(delegate),
    )

    storage = Storage()
    code = Op.SSTORE(
        storage.store_next(0, "call result"),
        call_opcode(gas=Op.GAS, address=protocol_verifier),
    ) + Op.SSTORE(storage.store_next(0, "return data size"), Op.RETURNDATASIZE)
    caller = pre.deploy_contract(code=code, storage=storage.canary())

    state_test(
        pre=pre,
        tx=Transaction(sender=pre.fund_eoa(), to=caller),
        post={caller: Account(storage=storage)},
        expected_block_access_list=BlockAccessListExpectation(
            account_expectations={delegate: None}
        ),
    )


@pytest.mark.pre_alloc_mutable
@pytest.mark.with_all_protocol_verifiers
@pytest.mark.parametrize("entry", ["frame", "transaction"])
@pytest.mark.with_all_delegation_designations
def test_target_ignores_delegation_at_verifier(
    state_test: StateTestFiller,
    pre: Alloc,
    protocol_verifier: Address,
    delegation_designation: DelegationDesignation,
    entry: str,
) -> None:
    """
    Target a protocol verifier whose address holds a delegation
    indicator, with a frame and with a transaction of another type: the
    delegation is not followed, so the delegate neither runs in the
    verifier's account nor is accessed.
    """
    delegate = pre.deploy_contract(code=Op.SSTORE(0, 1) + Op.STOP)
    pre.deploy_contract(
        address=protocol_verifier,
        code=delegation_designation.designate(delegate),
    )
    sender = pre.fund_eoa()

    if entry == "frame":
        tx = Transaction(
            sender=sender,
            frames=[
                Frame.proof(sender),
                Frame.verify(),
                Frame.default(target=protocol_verifier, gas_limit=100_000),
            ],
        )
    elif entry == "transaction":
        tx = Transaction(sender=sender, to=protocol_verifier)
    else:
        raise ValueError(entry)

    state_test(
        pre=pre,
        tx=tx,
        post={
            sender: Account(nonce=1),
            protocol_verifier: Account(storage={}),
        },
        expected_block_access_list=BlockAccessListExpectation(
            account_expectations={delegate: None}
        ),
    )


@pytest.mark.pre_alloc_mutable
@pytest.mark.exception_test
@pytest.mark.with_all_protocol_verifiers
def test_verifier_address_as_sender(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    protocol_verifier: Address,
) -> None:
    """
    Send a frame transaction from a protocol verifier's address, which
    holds code approving everything: its `VERIFY` frame targets a
    protocol verifier, so it halts instead of running that code, and
    the transaction is invalid.
    """
    sender = pre.deploy_contract(
        address=protocol_verifier, code=APPROVE_ALL, balance=10**18
    )

    tx = Transaction(
        sender=sender,
        nonce=1,
        frames=[Frame.verify()],
        error=TransactionException.TYPE_6_INVALID_FRAME_EXECUTION,
    ).resolve_frames(fork)

    state_test(pre=pre, tx=tx, post={sender: Account(nonce=1)})


@pytest.mark.pre_alloc_mutable
@pytest.mark.with_all_call_opcodes
def test_call_runs_code_at_removed_p256_verifier(
    state_test: StateTestFiller,
    pre: Alloc,
    call_opcode: Op,
) -> None:
    """
    Call the address of the removed P-256 protocol verifier, which holds
    code: the address is an ordinary account, so the call runs its code
    and succeeds instead of halting.
    """
    verifier_code = Op.MSTORE(0, 1) + Op.RETURN(0, 32)
    pre.deploy_contract(address=Spec.REMOVED_P256_VERIFIER, code=verifier_code)

    storage = Storage()
    code = (
        Op.SSTORE(
            storage.store_next(1, "call result"),
            call_opcode(gas=Op.GAS, address=Spec.REMOVED_P256_VERIFIER),
        )
        + Op.SSTORE(
            storage.store_next(32, "return data size"), Op.RETURNDATASIZE
        )
        + Op.SSTORE(
            storage.store_next(len(verifier_code), "code size"),
            Op.EXTCODESIZE(Spec.REMOVED_P256_VERIFIER),
        )
    )
    caller = pre.deploy_contract(code=code, storage=storage.canary())

    state_test(
        pre=pre,
        tx=Transaction(sender=pre.fund_eoa(), to=caller),
        post={caller: Account(storage=storage)},
    )


@pytest.mark.pre_alloc_mutable
@pytest.mark.parametrize(
    "valid",
    [
        pytest.param(True, id="code_accepts_invalid_proof"),
        pytest.param(
            False,
            id="code_rejects_valid_proof",
            marks=pytest.mark.exception_test,
        ),
    ],
)
def test_proof_frame_runs_code_at_removed_p256_verifier(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    valid: bool,
) -> None:
    """
    Prove a P-256 claim with a proof frame targeting the address of the
    removed P-256 protocol verifier: the address is a contract verifier,
    so its code decides the claim, not the P-256 signature. An invalid
    signature holds under code that accepts it, a valid one fails under
    code that rejects it, and the call accesses the account.
    """
    pre.deploy_contract(
        address=Spec.REMOVED_P256_VERIFIER,
        code=Op.STOP if valid else Op.REVERT(0, 0),
    )
    sender = pre.fund_eoa()
    proof = Frame.proof(
        P256_SIGNER,
        msg=DIGEST,
        target=Spec.REMOVED_P256_VERIFIER,
        gas_limit=50_000,
    )
    if valid:
        # Off the curve: the removed verifier would have rejected it.
        proof.data = Bytes(proof.data[:-1] + bytes([proof.data[-1] ^ 1]))

    tx = Transaction(
        sender=sender,
        frames=[Frame.proof(sender), proof, Frame.verify()],
        error=(
            None
            if valid
            else TransactionException.TYPE_6_INVALID_FRAME_EXECUTION
        ),
    ).resolve_frames(fork)

    state_test(
        pre=pre,
        tx=tx,
        post={sender: Account(nonce=1 if valid else 0)},
        expected_block_access_list=(
            BlockAccessListExpectation(
                account_expectations={
                    Spec.REMOVED_P256_VERIFIER: BalAccountExpectation.empty()
                }
            )
            if valid
            else None
        ),
    )
