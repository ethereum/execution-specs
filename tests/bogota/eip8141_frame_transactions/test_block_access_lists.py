"""
Block access list tests for
[EIP-8141: Frame Transaction](https://eips.ethereum.org/EIPS/eip-8141).

The EIP-7928 block-level access list is committed to in the block
header, so it is consensus-visible on the frame-specific rollback
paths. A write discarded by an atomic-batch unroll or by a frame revert
must be dropped from the BAL and the slot re-filed as a bare access,
while the sender's nonce bump — which no rollback undoes — must stay
recorded.
"""

import pytest
from execution_testing import (
    LEANSPHINCS_VERIFIER,
    SECP256K1_VERIFIER,
    Account,
    Address,
    Alloc,
    BalAccountExpectation,
    BalBalanceChange,
    BalNonceChange,
    BalStorageChange,
    BalStorageSlot,
    Block,
    BlockAccessListExpectation,
    BlockchainTestFiller,
    Fork,
    Frame,
    FrameOutcome,
    GasFee,
    Hash,
    LeanSphincsKey,
    Op,
    StateTestFiller,
    Transaction,
)

from tests.frontier.precompiles.spec import Spec as EcrecoverSpec

from .proof_helpers import (
    WIDE_DIGEST,
    protocol_verifier_proof,
    signed_digest,
)
from .spec import Spec, ref_spec_8141

REFERENCE_SPEC_GIT_PATH = ref_spec_8141.git_path
REFERENCE_SPEC_VERSION = ref_spec_8141.version

pytestmark = pytest.mark.valid_from("Bogota")

ECRECOVER_ADDRESS = EcrecoverSpec.ECRECOVER
"""The `ecrecover` precompile, which no secp256k1 proof calls."""

IDENTITY_ADDRESS = Address(0x04)
"""The identity precompile, which a contract verifier may `STATICCALL`."""

SLOT = 0x01
"""Storage slot the target contracts write."""

WRITTEN_VALUE = 0x42
"""Value the target contracts write to `SLOT`."""

# A fresh SSTORE is charged state gas under EIP-8037 and a frame
# transaction holds no state gas reservoir, so a writing frame needs
# more than the default frame gas.
WRITE_FRAME_GAS = 200_000


@pytest.mark.parametrize(
    "committed",
    [
        pytest.param(True, id="committed"),
        pytest.param(False, id="unrolled"),
    ],
)
def test_bal_atomic_batch_write(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
    fork: Fork,
    committed: bool,
) -> None:
    """
    Record an atomic batch's storage write in the BAL only when the
    batch commits; an unrolled batch's write is re-filed as a bare
    access (EIP-8141 atomic batch behavior; EIP-7928 exceptional halts).
    """
    sender = pre.fund_eoa()
    target_code = Op.SSTORE(SLOT, WRITTEN_VALUE) + Op.STOP
    target = pre.deploy_contract(code=target_code)
    terminator_code = Op.STOP if committed else Op.REVERT(0, 0)
    terminator = pre.deploy_contract(code=terminator_code)

    tx = Transaction(
        sender=sender,
        frames=[
            Frame.verify(),
            # Succeeds either way; an unrolled batch keeps the status.
            Frame.sender(
                flags=Spec.ATOMIC_BATCH_FLAG,
                target=target,
                code=target_code,
                gas_limit=WRITE_FRAME_GAS,
                outcome=FrameOutcome.SUCCESS
                if committed
                else FrameOutcome.UNROLLED,
            ),
            Frame.sender(
                target=terminator,
                code=terminator_code,
                outcome=FrameOutcome.SUCCESS
                if committed
                else FrameOutcome.REVERT,
            ),
        ],
    ).resolve_frames(fork)

    if committed:
        target_expectation = BalAccountExpectation(
            storage_changes=[
                BalStorageSlot(
                    slot=SLOT,
                    slot_changes=[
                        BalStorageChange(
                            block_access_index=1, post_value=WRITTEN_VALUE
                        )
                    ],
                )
            ]
        )
        target_post = Account(storage={SLOT: WRITTEN_VALUE})
    else:
        # Unrolled write: the slot is a bare access, not a change.
        target_expectation = BalAccountExpectation(
            storage_changes=[],
            storage_reads=[SLOT],
        )
        target_post = Account(storage={SLOT: 0})

    block = Block(
        txs=[tx],
        expected_block_access_list=BlockAccessListExpectation(
            account_expectations={
                target: target_expectation,
                # An unroll rolls back the batch's writes but never the
                # sender's nonce bump.
                sender: BalAccountExpectation(
                    nonce_changes=[
                        BalNonceChange(block_access_index=1, post_nonce=1)
                    ],
                ),
            },
        ),
    )

    blockchain_test(
        pre=pre,
        blocks=[block],
        post={
            sender: Account(nonce=1),
            target: target_post,
        },
    )


def test_bal_atomic_batch_skipped_frame_absent(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
    fork: Fork,
) -> None:
    """
    Keep a skipped atomic-batch frame's target out of the BAL: the
    first batch frame reverts, the remaining batch frame never executes
    and never accesses its target (EIP-8141 atomic batch behavior).
    """
    sender = pre.fund_eoa()
    reverter_code = Op.REVERT(0, 0)
    reverter = pre.deploy_contract(code=reverter_code)
    skipped_target = pre.deploy_contract(
        code=Op.SSTORE(SLOT, WRITTEN_VALUE) + Op.STOP
    )

    tx = Transaction(
        sender=sender,
        frames=[
            Frame.verify(),
            Frame.sender(
                flags=Spec.ATOMIC_BATCH_FLAG,
                target=reverter,
                code=reverter_code,
                outcome=FrameOutcome.REVERT,
            ),
            Frame.sender(
                target=skipped_target,
                gas_limit=WRITE_FRAME_GAS,
                outcome=FrameOutcome.SKIPPED,
            ),
        ],
    ).resolve_frames(fork)

    block = Block(
        txs=[tx],
        expected_block_access_list=BlockAccessListExpectation(
            account_expectations={skipped_target: None},
        ),
    )

    blockchain_test(
        pre=pre,
        blocks=[block],
        post={
            sender: Account(nonce=1),
            skipped_target: Account(storage={SLOT: 0}),
        },
    )


def test_bal_frame_revert_write_dropped(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
    fork: Fork,
) -> None:
    """
    Drop a reverting (non-batch) frame's storage write from the BAL,
    re-filing the slot as a bare access (EIP-7928 exceptional halts).
    """
    sender = pre.fund_eoa()
    target_code = Op.SSTORE(SLOT, WRITTEN_VALUE) + Op.REVERT(0, 0)
    target = pre.deploy_contract(code=target_code)

    tx = Transaction(
        sender=sender,
        frames=[
            Frame.verify(),
            Frame.sender(
                target=target,
                code=target_code,
                gas_limit=WRITE_FRAME_GAS,
                outcome=FrameOutcome.REVERT,
            ),
        ],
    ).resolve_frames(fork)

    block = Block(
        txs=[tx],
        expected_block_access_list=BlockAccessListExpectation(
            account_expectations={
                target: BalAccountExpectation(
                    storage_changes=[],
                    storage_reads=[SLOT],
                )
            },
        ),
    )

    blockchain_test(
        pre=pre,
        blocks=[block],
        post={
            sender: Account(nonce=1),
            target: Account(storage={SLOT: 0}),
        },
    )


@pytest.mark.with_all_delegation_designations
def test_bal_unaffordable_designation_absent(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
    fork: Fork,
) -> None:
    """
    Keep a frame's designated address out of the BAL when the frame's
    gas cannot cover the designation's access: resolution halts before
    reading the designated account, while the target it did access is
    filed as a bare access.

    The receipts alone cannot tell this apart from a failure inside the
    resolved code, since either forfeits the whole frame gas limit — the
    BAL is what distinguishes them.
    """
    sender = pre.fund_eoa()
    delegate = pre.deploy_contract(code=Op.SSTORE(SLOT, WRITTEN_VALUE))
    authority = pre.fund_eoa(delegation=delegate)

    tx = Transaction(
        sender=sender,
        frames=[
            Frame.verify(),
            # The most gas that still cannot afford the designation's
            # access.
            Frame.sender(
                target=authority,
                delegated=True,
                gas_limit_delta=-1,
                outcome=FrameOutcome.HALT,
            ),
        ],
    ).resolve_frames(fork)

    block = Block(
        txs=[tx],
        expected_block_access_list=BlockAccessListExpectation(
            account_expectations={
                authority: BalAccountExpectation.empty(),
                delegate: None,
            },
        ),
    )

    blockchain_test(
        pre=pre,
        blocks=[block],
        post={
            sender: Account(nonce=1),
            delegate: Account(storage={SLOT: 0}),
        },
    )


@pytest.mark.parametrize(
    "mode",
    [
        pytest.param(Spec.MODE_DEFAULT, id="default_frame"),
        pytest.param(Spec.MODE_SENDER, id="sender_frame"),
    ],
)
@pytest.mark.with_all_delegation_designations
def test_bal_designation_without_account(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    mode: int,
) -> None:
    """
    File a frame target's designated address in the BAL as a bare
    access when no account exists there: resolution reads the address,
    paying its cold access, and runs empty code without creating it.
    """
    sender = pre.fund_eoa()
    delegate = pre.nonexistent_account()
    authority = pre.fund_eoa(delegation=delegate)

    tx = Transaction(
        sender=sender,
        frames=[
            Frame.verify(),
            Frame(mode=mode, target=authority, delegated=True),
        ],
    ).resolve_frames(fork)

    state_test(
        pre=pre,
        tx=tx,
        post={sender: Account(nonce=1), delegate: Account.NONEXISTENT},
        expected_block_access_list=BlockAccessListExpectation(
            account_expectations={
                authority: BalAccountExpectation.empty(),
                delegate: BalAccountExpectation.empty(),
            },
        ),
    )


def test_bal_sponsored_payer_and_sender(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
    fork: Fork,
) -> None:
    """
    Attribute a sponsored frame transaction in the BAL: a non-sender
    payer's fee balance change and the sender's nonce bump land on
    distinct accounts (EIP-8141 APPROVE_PAYMENT, no sender-equality).
    """
    # The transaction tips nothing, so the payer is charged the genesis
    # base fee per gas.
    fee_per_gas = 7
    start_balance = 10**18

    sender = pre.fund_eoa(amount=start_balance)
    payer = pre.fund_eoa(amount=start_balance)
    target_code = (
        Op.SSTORE(
            SLOT,
            WRITTEN_VALUE,
            key_warm=False,
            original_value=0,
            current_value=0,
            new_value=WRITTEN_VALUE,
        )
        + Op.STOP
    )
    target = pre.deploy_contract(code=target_code)

    # The gas is pinned so a gas change fails on the receipt rather than
    # as an opaque payer balance mismatch.
    tx = Transaction(
        sender=sender,
        max_priority_fee_per_gas=0,
        frames=[
            Frame.proof(sender),
            Frame.proof(payer),
            Frame.verify(flags=Spec.APPROVE_EXECUTION),
            Frame.verify(flags=Spec.APPROVE_PAYMENT, target=payer),
            Frame.sender(
                target=target,
                code=target_code,
                gas_limit=WRITE_FRAME_GAS,
            ),
        ],
    ).resolve_frames(fork, payer=payer)
    payer_post_balance = (
        start_balance
        - tx.frame_settlement(fork).payer_gas_used() * fee_per_gas
    )

    block = Block(
        txs=[tx],
        expected_block_access_list=BlockAccessListExpectation(
            account_expectations={
                # The empty lists are the point: the fee lands only on
                # the payer and the nonce bump only on the sender.
                sender: BalAccountExpectation(
                    nonce_changes=[
                        BalNonceChange(block_access_index=1, post_nonce=1)
                    ],
                    balance_changes=[],
                ),
                payer: BalAccountExpectation(
                    nonce_changes=[],
                    balance_changes=[
                        BalBalanceChange(
                            block_access_index=1,
                            post_balance=payer_post_balance,
                        )
                    ],
                ),
                target: BalAccountExpectation(
                    storage_changes=[
                        BalStorageSlot(
                            slot=SLOT,
                            slot_changes=[
                                BalStorageChange(
                                    block_access_index=1,
                                    post_value=WRITTEN_VALUE,
                                )
                            ],
                        )
                    ],
                ),
            },
        ),
    )

    blockchain_test(
        pre=pre,
        blocks=[block],
        post={
            sender: Account(nonce=1, balance_change=0),
            payer: Account(
                nonce_change=0,
                balance_change=-GasFee(
                    tx, gas=tx.frame_settlement(fork).payer_gas_used()
                ),
            ),
            target: Account(storage={SLOT: WRITTEN_VALUE}),
        },
    )


def test_bal_proof_frame_accounts(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
    fork: Fork,
) -> None:
    """
    Record in the block access list the contract verifier a proof frame
    calls, and a precompile that verifier `STATICCALL`s, but neither the
    protocol verifiers nor the `ecrecover` precompile.

    A contract verifier is accessed by the proof frame's call (EIP-7928).
    Evaluating a protocol verifier reads no state, so it adds nothing to
    the block access list. The secp256k1 protocol verifier checks its
    signatures itself: it does not call `ecrecover`, so that precompile
    is not accessed by the transaction. The
    distinction is invisible in state -- none of these addresses has
    storage, balance or nonce to change -- but the BAL is committed to
    in the block header, so it alone shows the difference.
    """
    sender = pre.fund_eoa()
    target = pre.deploy_contract(code=Op.STOP)
    contract_verifier = pre.deploy_contract(
        code=Op.POP(Op.STATICCALL(gas=10_000, address=IDENTITY_ADDRESS))
        + Op.STOP
    )

    tx = Transaction(
        sender=sender,
        frames=[
            # Proof 0 authorizes the default code; no frame references
            # the others.
            Frame.proof(sender),
            Frame.proof(LeanSphincsKey(b"\x01" * 32), msg=WIDE_DIGEST),
            Frame.proof(
                key=Hash(1),
                msg=Hash(1),
                proof=b"",
                target=contract_verifier,
                gas_limit=100_000,
            ),
            Frame.verify(),
            Frame.sender(target=target),
        ],
    ).resolve_frames(fork)

    block = Block(
        txs=[tx],
        expected_block_access_list=BlockAccessListExpectation(
            account_expectations={
                contract_verifier: BalAccountExpectation.empty(),
                IDENTITY_ADDRESS: BalAccountExpectation.empty(),
                # `None` asserts absence.
                SECP256K1_VERIFIER: None,
                LEANSPHINCS_VERIFIER: None,
                ECRECOVER_ADDRESS: None,
            },
        ),
    )

    blockchain_test(
        pre=pre,
        blocks=[block],
        post={sender: Account(nonce=1)},
    )


@pytest.mark.with_all_protocol_verifiers
@pytest.mark.parametrize(
    "touch",
    [
        "evaluated_only",
        "staticcall",
        "call_in_reverting_frame",
        "frame_target",
        "balance",
        "extcodehash",
    ],
)
def test_bal_protocol_verifier_touched(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    protocol_verifier: Address,
    touch: str,
) -> None:
    """
    List a protocol verifier in the block access list once anything but
    a proof frame's evaluation touches it, in a transaction whose proof
    frame also evaluates it.

    Only the evaluation is exempt (EIP-8141 protocol verifiers). A call
    to the verifier or a frame that targets it halts, and a reverting
    frame discards its accesses, yet each still read the account
    (EIP-7928 exceptional halts).
    """
    sender = pre.fund_eoa()
    proofs = [Frame.proof(sender)]
    if protocol_verifier != sender.proof_verifier:
        # The default code needs the sender's own proof besides.
        proofs.append(
            protocol_verifier_proof(
                protocol_verifier, sender, msg=signed_digest(protocol_verifier)
            )
        )

    written = Op.SSTORE(
        SLOT,
        WRITTEN_VALUE,
        key_warm=False,
        original_value=0,
        current_value=0,
        new_value=WRITTEN_VALUE,
    )
    outcome = FrameOutcome.SUCCESS
    if touch == "evaluated_only":
        code = written
    elif touch == "staticcall":
        code = (
            Op.POP(
                Op.STATICCALL(
                    gas=0, address=protocol_verifier, address_warm=False
                )
            )
            + written
        )
    elif touch == "call_in_reverting_frame":
        code = (
            Op.POP(
                Op.CALL(gas=0, address=protocol_verifier, address_warm=False)
            )
            + written
            + Op.REVERT(0, 0)
        )
        outcome = FrameOutcome.REVERT
    elif touch == "frame_target":
        code = written
    elif touch == "balance":
        code = (
            Op.POP(Op.BALANCE(address=protocol_verifier, address_warm=False))
            + written
        )
    elif touch == "extcodehash":
        code = (
            Op.POP(
                Op.EXTCODEHASH(address=protocol_verifier, address_warm=False)
            )
            + written
        )
    else:
        raise ValueError(f"unknown touch: {touch}")
    toucher = pre.deploy_contract(code=code)

    frames = [
        *proofs,
        Frame.verify(),
        Frame.sender(
            target=toucher,
            code=code,
            gas_limit=WRITE_FRAME_GAS,
            outcome=outcome,
        ),
    ]
    if touch == "frame_target":
        frames.append(
            Frame.default(target=protocol_verifier, outcome=FrameOutcome.HALT)
        )
    tx = Transaction(sender=sender, frames=frames).resolve_frames(fork)

    state_test(
        pre=pre,
        tx=tx,
        post={
            sender: Account(nonce=1),
            toucher: Account(
                storage={
                    SLOT: WRITTEN_VALUE
                    if outcome is FrameOutcome.SUCCESS
                    else 0
                }
            ),
        },
        expected_block_access_list=BlockAccessListExpectation(
            account_expectations={
                protocol_verifier: (
                    None
                    if touch == "evaluated_only"
                    else BalAccountExpectation.empty()
                ),
            },
        ),
    )


@pytest.mark.with_all_protocol_verifiers
@pytest.mark.parametrize(
    "budget",
    ["warm_access", "one_gas_short_of_cold_access", "cold_access"],
)
def test_bal_protocol_verifier_target_entry_charge(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    protocol_verifier: Address,
    budget: str,
) -> None:
    """
    List the protocol verifier a frame targets in the block access list
    only when the frame's gas covers the verifier's cold access.

    The frame halts and forfeits its budget at every budget, so its
    receipt cannot tell a halt on the access charge from the halt on the
    claim-only target: the block access list alone shows that outside a
    proof frame a protocol verifier is not warm.
    """
    sender = pre.fund_eoa()

    entry_gas = fork.frame_entry_gas_calculator()
    if budget == "warm_access":
        gas_limit = entry_gas(target_warm=True)
    elif budget == "one_gas_short_of_cold_access":
        gas_limit = entry_gas(target_warm=False) - 1
    elif budget == "cold_access":
        gas_limit = entry_gas(target_warm=False)
    else:
        raise ValueError(f"unknown budget: {budget}")

    tx = Transaction(
        sender=sender,
        frames=[
            Frame.verify(),
            Frame.default(
                target=protocol_verifier,
                gas_limit=gas_limit,
                outcome=FrameOutcome.HALT,
            ),
        ],
    ).resolve_frames(fork)

    state_test(
        pre=pre,
        tx=tx,
        post={sender: Account(nonce=1)},
        expected_block_access_list=BlockAccessListExpectation(
            account_expectations={
                protocol_verifier: (
                    BalAccountExpectation.empty()
                    if budget == "cold_access"
                    else None
                ),
            },
        ),
    )
