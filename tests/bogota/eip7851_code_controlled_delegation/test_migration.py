"""
Tests of a key retirement in one frame transaction under
[EIP-7851: Code-Controlled EOA Delegation](https://eips.ethereum.org/EIPS/eip-7851).
"""

from typing import Any, Dict, Tuple

import pytest
from execution_testing import (
    EOA,
    LEANSPHINCS_VERIFIER,
    SECP256K1_VERIFIER,
    Account,
    Address,
    Alloc,
    BalAccountExpectation,
    BalCodeChange,
    Block,
    BlockAccessListExpectation,
    BlockchainTestFiller,
    Bytecode,
    Bytes,
    Conditional,
    DelegationDesignation,
    Fork,
    Frame,
    FrameFlag,
    FrameOutcome,
    Hash,
    LeanSphincsKey,
    Op,
    StateTestFiller,
    Transaction,
    TransactionException,
    TransactionType,
)

from ..eip8141_frame_transactions.proof_helpers import has_claim
from ..eip8141_frame_transactions.spec import Spec as FrameSpec
from .spec import ref_spec_7851

REFERENCE_SPEC_GIT_PATH = ref_spec_7851.git_path
REFERENCE_SPEC_VERSION = ref_spec_7851.version

pytestmark = pytest.mark.valid_from("EIP7851")

PQ_SLOT = 1
"""The first of the two slots that hold the stored post-quantum key."""
CHECKED_SLOT = 3

PQ_KEY = LeanSphincsKey(b"\x22" * 32)
PQ_KEY_WORDS = (
    bytes(PQ_KEY)[:32],
    bytes(PQ_KEY)[32:].ljust(32, b"\x00"),
)
"""The key as the wallet stores it: two words, the second zero-padded."""


def pq_claim(
    key_head: Bytecode, key_tail: Bytecode, msg_head: Bytecode | int = 0
) -> Bytecode:
    """
    Return code testing for a leanSPHINCS claim of the 40-byte key whose
    two words are `key_head` and `key_tail`, over the 40-byte `msg` that
    starts with the word `msg_head` and ends with zero bytes, which stands
    for the signature hash when `msg_head` is zero.
    """
    length = FrameSpec.CLAIM_LENGTHS_SIZE + 2 * len(bytes(PQ_KEY))
    return (
        Op.MSTORE(0, (len(bytes(PQ_KEY)) << 248) | (40 << 240))
        + Op.MSTORE(2, key_head)
        + Op.MSTORE(34, key_tail)
        + Op.MSTORE(42, msg_head)
        + Op.MSTORE(74, 0)
        + Op.HASCLAIM(LEANSPHINCS_VERIFIER, 0, length)
    )


STORED_PQ_CLAIM = pq_claim(Op.SLOAD(PQ_SLOT), Op.SLOAD(PQ_SLOT + 1))
"""Test for the stored key's claim over the signature hash."""


def require(condition: Bytecode) -> Bytecode:
    """Revert unless `condition` holds."""
    return Conditional(
        condition=condition, if_true=Op.JUMPDEST, if_false=Op.REVERT(0, 0)
    )


VERIFY = Conditional(
    condition=Op.ISZERO(Op.SLOAD(PQ_SLOT)),
    if_true=require(has_claim(SECP256K1_VERIFIER, Op.ADDRESS)),
    if_false=require(STORED_PQ_CLAIM),
) + Op.APPROVE(0, 0, FrameFlag.APPROVE_EXECUTION | FrameFlag.APPROVE_PAYMENT)
"""Approve for the ECDSA key until a post-quantum key is stored."""

MIGRATE_DATA_LENGTH = 32 + len(bytes(PQ_KEY))

MIGRATE = (
    require(Op.EQ(Op.CALLER, Op.ADDRESS))
    + require(Op.ISZERO(Op.SLOAD(PQ_SLOT)))
    + Op.MSTORE(128, Op.ADDRESS)
    + Op.MSTORE(160, Op.CALLDATALOAD(0))
    + require(
        pq_claim(
            Op.CALLDATALOAD(32), Op.CALLDATALOAD(64), Op.SHA3(128, 64)
        )
    )
    + Op.SSTORE(PQ_SLOT, Op.CALLDATALOAD(32))
    + Op.SSTORE(PQ_SLOT + 1, Op.CALLDATALOAD(64))
    + Op.SETSELFDELEGATE(Op.CALLDATALOAD(0))
)
"""
`migrate(delegate, key)`: store a key that signed for this account and
delegate, then disable ECDSA.
"""

SELF_CHECK = (
    require(STORED_PQ_CLAIM)
    + Op.EXTCODECOPY(Op.ADDRESS, 0, 0, 3)
    + require(
        Op.EQ(
            Op.SHR(232, Op.MLOAD(0)),
            int.from_bytes(DelegationDesignation.ECDSA_DISABLED),
        )
    )
    + Op.SSTORE(CHECKED_SLOT, 1)
    + Op.STOP
)
"""
Check that the stored key signed this transaction and that the account
now holds the ECDSA-disabled indicator.
"""

REDELEGATE = require(Op.EQ(Op.CALLER, Op.ADDRESS)) + Op.SETSELFDELEGATE(
    Op.CALLDATALOAD(0)
)
"""`redelegate(delegate)`, for the account itself."""

WALLET = Conditional(
    condition=Op.ISZERO(Op.CALLDATASIZE),
    if_true=VERIFY,
    if_false=Conditional(
        condition=Op.EQ(Op.CALLDATASIZE, MIGRATE_DATA_LENGTH),
        if_true=MIGRATE,
        if_false=Conditional(
            condition=Op.EQ(Op.CALLDATASIZE, 32),
            if_true=REDELEGATE,
            if_false=SELF_CHECK,
        ),
    ),
)
"""
A wallet for these tests, dispatching on the size of its input: none
verifies, one word redelegates, a word and a key migrate, anything else
is the self check.
"""

RECORDER = Op.SSTORE(0, Op.CALLER) + Op.STOP
"""Code that stores its caller."""


def retirement(
    account: EOA,
    wallet: Address,
    atomic: bool = True,
    checked: bool = True,
    ends: Tuple[Dict[str, Any], Dict[str, Any]] | None = None,
) -> Transaction:
    """
    Return the frame transaction that retires `account`'s ECDSA key: a
    frame stores a post-quantum key and disables ECDSA, in a batch with
    a second frame that checks the result under the new indicator when
    `checked`. With `ends`, the two frames expect to end as they say, and
    the gas of every frame is left unpinned.
    """
    migrate_ends: Dict[str, Any] = {}
    check_ends: Dict[str, Any] = {}
    unpinned: Dict[str, Any] = {}
    if ends is not None:
        unpinned = {"pin_gas": False}
        migrate_ends = {**ends[0], **unpinned}
        check_ends = {**ends[1], **unpinned}
    possession = Bytes(
        Hash(account, left_padding=True) + Hash(wallet, left_padding=True)
    ).keccak256() + bytes(8)
    proofs = [
        Frame.proof(account, **unpinned),
        Frame.proof(PQ_KEY, msg=possession, **unpinned),
    ]
    if checked:
        proofs.append(Frame.proof(PQ_KEY, **unpinned))
    flags = FrameFlag(0)
    if atomic:
        flags = FrameFlag.ATOMIC_BATCH
    return Transaction(
        sender=account,
        nonce=1,
        frames=[
            *proofs,
            Frame.verify(gas_limit=60_000, **unpinned),
            Frame.sender(
                data=Hash(wallet, left_padding=True) + bytes(PQ_KEY),
                flags=flags,
                gas_limit=200_000,
                state_gas_limit=200_000,
                **migrate_ends,
            ),
            Frame.sender(
                data=b"\x01",
                gas_limit=200_000,
                state_gas_limit=200_000,
                **check_ends,
            ),
        ],
    )


def call_as(
    account: EOA, nonce: int, proof: Frame, **call: object
) -> Transaction:
    """
    Return a frame transaction of `account` that `proof` authorizes and
    whose one `SENDER` frame is `call`.
    """
    return Transaction(
        sender=account,
        nonce=nonce,
        frames=[
            proof,
            Frame.verify(gas_limit=60_000),
            Frame.sender(gas_limit=200_000, state_gas_limit=200_000, **call),
        ],
    )


@pytest.mark.parametrize(
    "atomic,self_check_passes",
    [
        pytest.param(True, True, id="checked"),
        pytest.param(True, False, id="check_fails"),
        pytest.param(False, False, id="check_fails_outside_the_batch"),
    ],
)
def test_key_retirement_in_one_transaction(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    atomic: bool,
    self_check_passes: bool,
) -> None:
    """
    Retire the ECDSA key of a delegated account in one frame transaction:
    the key approves, a frame stores a post-quantum key and disables
    ECDSA, and a second frame checks the result under the new indicator.
    A failed check unrolls the migration when the two frames are a batch.
    """
    wallet = pre.deploy_contract(code=WALLET)
    account = pre.fund_eoa(delegation=wallet)
    # A failed check unrolls a migration that succeeded, so the
    # migration frame's own failure would not look the same.
    migrated = {
        "outcome": FrameOutcome.SUCCESS,
        "state_gas_used": (
            Op.SSTORE(PQ_SLOT, 1) + Op.SSTORE(PQ_SLOT + 1, 1)
        ).state_cost(fork),
    }
    if self_check_passes:
        checked = {
            "outcome": FrameOutcome.SUCCESS,
            "state_gas_used": Op.SSTORE(CHECKED_SLOT, 1).state_cost(fork),
        }
        ends = (migrated, checked)
    elif atomic:
        ends = (
            {"outcome": FrameOutcome.UNROLLED},
            {"outcome": FrameOutcome.REVERT},
        )
    else:
        ends = (migrated, {"outcome": FrameOutcome.REVERT})
    tx = retirement(
        account, wallet, atomic=atomic, checked=self_check_passes, ends=ends
    ).resolve_frames(fork, pin_total_gas=False)

    if atomic and not self_check_passes:
        after = Account(
            code=DelegationDesignation.ECDSA_ENABLED.designate(wallet),
            storage={},
        )
    else:
        after = Account(
            code=DelegationDesignation.ECDSA_DISABLED.designate(wallet),
            storage={
                PQ_SLOT: PQ_KEY_WORDS[0],
                PQ_SLOT + 1: PQ_KEY_WORDS[1],
                CHECKED_SLOT: int(self_check_passes),
            },
        )
    state_test(pre=pre, tx=tx, post={account: after})


@pytest.fixture
def wallet(pre: Alloc) -> Address:
    """The wallet the account is delegated to."""
    return pre.deploy_contract(code=WALLET)


@pytest.fixture
def sender(pre: Alloc, wallet: Address) -> EOA:
    """The delegated account, which signs the default typed transactions."""
    return pre.fund_eoa(delegation=wallet)


@pytest.mark.with_all_typed_transactions(
    selector=lambda tx_type: tx_type != TransactionType.FRAME
)
@pytest.mark.parametrize(
    "retired",
    [
        pytest.param("in_an_earlier_block", marks=pytest.mark.exception_test),
        pytest.param("earlier_in_the_block", marks=pytest.mark.exception_test),
        "not_yet",
    ],
)
def test_retired_key_signs_no_transaction(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
    sender: EOA,
    wallet: Address,
    typed_transaction: Transaction,
    retired: str,
) -> None:
    """
    Reject a transaction of any ECDSA-signed type that the retired key
    signs, in a later block and later in the block of the frame
    transaction that retired it. The same transaction is valid for the
    account before.
    """
    recorder = pre.deploy_contract(code=RECORDER)
    tx = typed_transaction.copy(nonce=1, to=recorder)
    recorded = Account(storage={})
    if retired == "in_an_earlier_block":
        tx = tx.copy(nonce=2, error=TransactionException.SENDER_NOT_EOA)
        blocks = [
            Block(txs=[retirement(sender, wallet)]),
            Block(txs=[tx], exception=tx.error),
        ]
    elif retired == "earlier_in_the_block":
        tx = tx.copy(nonce=2, error=TransactionException.SENDER_NOT_EOA)
        blocks = [
            Block(txs=[retirement(sender, wallet), tx], exception=tx.error)
        ]
    elif retired == "not_yet":
        blocks = [Block(txs=[tx])]
        recorded = Account(storage={0: sender})
    else:
        raise ValueError(retired)
    blockchain_test(pre=pre, blocks=blocks, post={recorder: recorded})


@pytest.mark.with_all_typed_transactions(
    selector=lambda tx_type: tx_type != TransactionType.FRAME
)
def test_key_retires_itself_in_a_transaction_it_signs(
    state_test: StateTestFiller,
    pre: Alloc,
    sender: EOA,
    typed_transaction: Transaction,
) -> None:
    """
    Disable ECDSA in a transaction of any ECDSA-signed type that the
    account sends to itself: the sender is checked before the transaction
    runs, so the last transaction the key signs is valid.
    """
    next_wallet = pre.deploy_contract(code=WALLET + Op.STOP)
    tx = typed_transaction.copy(
        to=sender, data=Hash(next_wallet, left_padding=True)
    )
    state_test(
        pre=pre,
        tx=tx,
        post={
            sender: Account(
                code=DelegationDesignation.ECDSA_DISABLED.designate(
                    next_wallet
                ),
                nonce=int(tx.nonce) + 1,
            ),
        },
    )


@pytest.mark.parametrize(
    "migrated",
    [pytest.param(True, marks=pytest.mark.exception_test), False],
)
def test_retired_key_proof_no_longer_approves(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
    migrated: bool,
) -> None:
    """
    Reject a frame transaction carrying the retired key's secp256k1
    proof. The proof still verifies; the wallet no longer approves for it
    once it stores another key. The same transaction is valid before.
    """
    wallet = pre.deploy_contract(code=WALLET)
    account = pre.fund_eoa(delegation=wallet)
    recorder = pre.deploy_contract(code=RECORDER)
    tx = call_as(
        account,
        2 if migrated else 1,
        Frame.proof(account),
        target=recorder,
    )
    if migrated:
        tx.error = TransactionException.TYPE_6_INVALID_FRAME_EXECUTION
        blocks = [
            Block(txs=[retirement(account, wallet)]),
            Block(txs=[tx], exception=tx.error),
        ]
        recorded = Account(storage={})
    else:
        blocks = [Block(txs=[tx])]
        recorded = Account(storage={0: account})
    blockchain_test(pre=pre, blocks=blocks, post={recorder: recorded})


@pytest.mark.exception_test
def test_retired_key_proof_gets_no_default_code(
    blockchain_test: BlockchainTestFiller, pre: Alloc
) -> None:
    """
    Reject a frame transaction carrying the retired key's secp256k1
    proof when the account's delegate never approves: the default code,
    which approves for that proof, runs only for an account whose own
    code is empty.
    """
    wallet = pre.deploy_contract(code=WALLET)
    account = pre.fund_eoa(delegation=wallet)
    recorder = pre.deploy_contract(code=RECORDER)
    idle = pre.deploy_contract(code=Op.STOP)
    tx = call_as(account, 2, Frame.proof(account), target=recorder)
    tx.error = TransactionException.TYPE_6_INVALID_FRAME_EXECUTION
    blockchain_test(
        pre=pre,
        blocks=[
            Block(txs=[retirement(account, idle, checked=False)]),
            Block(txs=[tx], exception=tx.error),
        ],
        post={
            recorder: Account(storage={}),
            account: Account(
                code=DelegationDesignation.ECDSA_DISABLED.designate(idle)
            ),
        },
    )


@pytest.mark.parametrize(
    "new_code",
    [
        "approves_payment",
        pytest.param("approves_nothing", marks=pytest.mark.exception_test),
    ],
)
def test_payment_is_approved_by_the_code_delegated_to_in_between(
    state_test: StateTestFiller, pre: Alloc, new_code: str
) -> None:
    """
    Run the new delegate's code in a `VERIFY` frame that follows the
    frame that redelegated, so the transaction is valid exactly when the
    new code approves payment. In each case the old code would decide
    the other way: it approves execution only, or for a one-byte input
    payment too.
    """
    old_code = Conditional(
        condition=Op.ISZERO(Op.CALLDATASIZE),
        if_true=Op.APPROVE(0, 0, FrameFlag.APPROVE_EXECUTION),
        if_false=Conditional(
            condition=Op.EQ(Op.CALLDATASIZE, 1),
            if_true=Op.APPROVE(0, 0, FrameFlag.APPROVE_PAYMENT),
            if_false=REDELEGATE,
        ),
    )
    if new_code == "approves_payment":
        new = pre.deploy_contract(
            code=Op.APPROVE(0, 0, FrameFlag.APPROVE_PAYMENT)
        )
        payment_input = b""
    elif new_code == "approves_nothing":
        new = pre.deploy_contract(code=Op.STOP)
        payment_input = b"\x01"
    else:
        raise ValueError(new_code)
    old = pre.deploy_contract(code=old_code)
    account = pre.fund_eoa(delegation=old)
    tx = Transaction(
        sender=account,
        nonce=1,
        frames=[
            Frame.verify(flags=FrameFlag.APPROVE_EXECUTION, gas_limit=60_000),
            Frame.sender(
                data=Hash(new, left_padding=True),
                gas_limit=200_000,
                state_gas_limit=200_000,
            ),
            Frame.verify(
                data=payment_input,
                flags=FrameFlag.APPROVE_PAYMENT,
                gas_limit=60_000,
            ),
        ],
    )
    if new_code == "approves_payment":
        after = Account(
            code=DelegationDesignation.ECDSA_DISABLED.designate(new), nonce=2
        )
    else:
        tx.error = TransactionException.TYPE_6_INVALID_FRAME_EXECUTION
        after = Account(
            code=DelegationDesignation.ECDSA_ENABLED.designate(old), nonce=1
        )
    state_test(pre=pre, tx=tx, post={account: after})


@pytest.mark.parametrize(
    "new_path", ["call", "redelegate", "redelegate_twice"]
)
def test_post_quantum_key_controls_the_account(
    blockchain_test: BlockchainTestFiller, pre: Alloc, new_path: str
) -> None:
    """
    After the retirement, authorize a frame transaction with the stored
    key's proof alone: to make a call as the account, to redelegate it,
    and to redelegate it again in the next frame, which already runs the
    code the first frame delegated to.
    """
    wallet = pre.deploy_contract(code=WALLET)
    next_wallet = pre.deploy_contract(code=WALLET + Op.STOP)
    account = pre.fund_eoa(delegation=wallet)
    recorder = pre.deploy_contract(code=RECORDER)

    if new_path == "call":
        tx = call_as(account, 2, Frame.proof(PQ_KEY), target=recorder)
        post = {recorder: Account(storage={0: account})}
    elif new_path == "redelegate":
        tx = call_as(
            account,
            2,
            Frame.proof(PQ_KEY),
            data=Hash(next_wallet, left_padding=True),
        )
        post = {
            account: Account(
                code=DelegationDesignation.ECDSA_DISABLED.designate(
                    next_wallet
                )
            )
        }
    else:
        last_wallet = pre.deploy_contract(code=WALLET + Op.INVALID)
        tx = call_as(
            account,
            2,
            Frame.proof(PQ_KEY),
            data=Hash(next_wallet, left_padding=True),
        )
        assert tx.frames is not None
        tx.frames.append(
            Frame.sender(
                data=Hash(last_wallet, left_padding=True),
                gas_limit=200_000,
                state_gas_limit=200_000,
            )
        )
        post = {
            account: Account(
                code=DelegationDesignation.ECDSA_DISABLED.designate(
                    last_wallet
                )
            )
        }
    blockchain_test(
        pre=pre,
        blocks=[Block(txs=[retirement(account, wallet)]), Block(txs=[tx])],
        post=post,
    )


@pytest.mark.parametrize("signers", ["every_account", "all_but_the_last"])
def test_one_transaction_retires_several_accounts(
    state_test: StateTestFiller, pre: Alloc, fork: Fork, signers: str
) -> None:
    """
    Disable the keys of three accounts from one frame transaction of a
    third party, each in a `DEFAULT` frame of one atomic batch, where each
    account's delegate requires that the transaction proves the account's
    own secp256k1 claim. Without the last account's proof its frame
    reverts and the batch leaves every account as it was. The block
    access list records one code change for each account, or none.
    """
    custodial = pre.deploy_contract(
        code=Conditional(
            condition=Op.EQ(Op.CALLDATASIZE, 32),
            if_true=require(has_claim(SECP256K1_VERIFIER, Op.ADDRESS))
            + Op.SETSELFDELEGATE(Op.CALLDATALOAD(0)),
            if_false=Op.REVERT(0, 0),
        )
    )
    new_wallet = pre.deploy_contract(code=Op.STOP)
    accounts = [pre.fund_eoa(delegation=custodial) for _ in range(3)]
    custodian = pre.fund_eoa()
    if signers == "every_account":
        proving = accounts
        outcomes = [FrameOutcome.SUCCESS] * 3
        code = DelegationDesignation.ECDSA_DISABLED.designate(new_wallet)
        code_changes = [BalCodeChange(block_access_index=1, new_code=code)]
    elif signers == "all_but_the_last":
        proving = accounts[:2]
        outcomes = [
            FrameOutcome.UNROLLED,
            FrameOutcome.UNROLLED,
            FrameOutcome.REVERT,
        ]
        code = DelegationDesignation.ECDSA_ENABLED.designate(custodial)
        code_changes = []
    else:
        raise ValueError(signers)
    batch = [FrameFlag.ATOMIC_BATCH, FrameFlag.ATOMIC_BATCH, FrameFlag(0)]
    frames = [Frame.proof(custodian), *(Frame.proof(a) for a in proving)]
    frames.append(Frame.verify())
    for account, flags, outcome in zip(accounts, batch, outcomes, strict=True):
        frames.append(
            Frame.default(
                target=account,
                data=Hash(new_wallet, left_padding=True),
                flags=flags,
                outcome=outcome,
                # The receipts pin how each frame ends, not what it costs.
                pin_gas=False,
                gas_limit=200_000,
                state_gas_limit=200_000,
            )
        )
    tx = Transaction(sender=custodian, frames=frames).resolve_frames(
        fork, pin_total_gas=False
    )
    state_test(
        pre=pre,
        tx=tx,
        post=dict.fromkeys(accounts, Account(code=code)),
        expected_block_access_list=BlockAccessListExpectation(
            account_expectations=dict.fromkeys(
                accounts, BalAccountExpectation(code_changes=code_changes)
            )
        ),
    )


def redelegating_wallet(otherwise: Bytecode) -> Bytecode:
    """
    Return delegate code that runs the instruction for a one-word input,
    from any caller, and runs `otherwise` for any other input.
    """
    return Conditional(
        condition=Op.EQ(Op.CALLDATASIZE, 32),
        if_true=Op.SETSELFDELEGATE(Op.CALLDATALOAD(0)),
        if_false=otherwise,
    )


@pytest.mark.parametrize("tested_by", ["its_own_delegate", "a_paymaster"])
def test_the_secp256k1_claim_of_a_disabled_account_still_holds(
    blockchain_test: BlockchainTestFiller, pre: Alloc, tested_by: str
) -> None:
    """
    Prove the secp256k1 claim of an account after it disabled its ECDSA
    key: the instruction disables the key for transactions of other types
    and for authorizations, and `HASCLAIM` tests the claim alone. A
    delegate that approves on the account's own claim keeps approving on
    the retired key's proof, and a paymaster that pays on its owner's
    claim keeps paying.
    """
    recorder = pre.deploy_contract(code=RECORDER)
    budget = {"gas_limit": 300_000, "state_gas_limit": 500_000}
    if tested_by == "its_own_delegate":
        delegate = pre.deploy_contract(
            code=redelegating_wallet(
                require(has_claim(SECP256K1_VERIFIER, Op.ADDRESS))
                + Op.APPROVE(
                    0,
                    0,
                    FrameFlag.APPROVE_EXECUTION | FrameFlag.APPROVE_PAYMENT,
                )
            )
        )
        account = pre.fund_eoa(delegation=delegate)
        sender = account
        tx = Transaction(
            sender=account,
            frames=[
                Frame.proof(account),
                Frame.verify(gas_limit=60_000),
                Frame.sender(target=recorder, **budget),
            ],
        )
        paid_by_another = {}
    elif tested_by == "a_paymaster":
        delegate = pre.deploy_contract(code=redelegating_wallet(Op.STOP))
        account = pre.fund_eoa(delegation=delegate)
        paymaster = pre.deploy_contract(
            code=require(has_claim(SECP256K1_VERIFIER, bytes(account)))
            + Op.APPROVE(0, 0, FrameFlag.APPROVE_PAYMENT),
            balance=10**18,
        )
        sender = pre.fund_eoa()
        tx = Transaction(
            sender=sender,
            frames=[
                Frame.proof(sender),
                Frame.proof(account),
                Frame.verify(
                    flags=FrameFlag.APPROVE_EXECUTION, gas_limit=60_000
                ),
                Frame.verify(
                    flags=FrameFlag.APPROVE_PAYMENT,
                    target=paymaster,
                    gas_limit=60_000,
                ),
                Frame.sender(target=recorder, **budget),
            ],
        )
        paid_by_another = {sender: Account(nonce_change=1, balance_change=0)}
    else:
        raise ValueError(tested_by)
    blockchain_test(
        pre=pre,
        blocks=[
            Block(
                txs=[
                    Transaction(
                        sender=pre.fund_eoa(),
                        to=account,
                        data=Hash(delegate, left_padding=True),
                    )
                ]
            ),
            Block(txs=[tx]),
        ],
        post={
            account: Account(
                code=DelegationDesignation.ECDSA_DISABLED.designate(delegate)
            ),
            recorder: Account(storage={0: sender}),
            **paid_by_another,
        },
    )
