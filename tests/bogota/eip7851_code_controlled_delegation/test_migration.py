"""
Tests of a key retirement in one frame transaction under
[EIP-7851: Code-Controlled EOA Delegation](https://eips.ethereum.org/EIPS/eip-7851).
"""

import pytest
from execution_testing import (
    EOA,
    Account,
    Address,
    Alloc,
    AuthorizationTuple,
    Block,
    BlockchainTestFiller,
    Bytecode,
    Bytes,
    Conditional,
    Frame,
    FrameFlag,
    LeanSphincsKey,
    Op,
    StateTestFiller,
    Transaction,
    TransactionException,
)

from ..eip8141_frame_transactions.spec import Spec

REFERENCE_SPEC_GIT_PATH = "EIPS/eip-7851.md"
REFERENCE_SPEC_VERSION = "51325b10abbaeec54e6e3516cab8a119419b7ca5"

pytestmark = pytest.mark.valid_from("EIP7851")

ECDSA_ENABLED = b"\xef\x01\x00"
ECDSA_DISABLED = b"\xef\x01\x01"

PQ_SLOT = 1
CHECKED_SLOT = 2

PQ_KEY = LeanSphincsKey(b"\x22" * 32)
SIG_HASH = Op.TXPARAM(Spec.TXPARAM_SIG_HASH)


def require(condition: Bytecode) -> Bytecode:
    """Revert unless `condition` holds."""
    return Conditional(
        condition=condition, if_true=Op.JUMPDEST, if_false=Op.REVERT(0, 0)
    )


VERIFY = Conditional(
    condition=Op.ISZERO(Op.SLOAD(PQ_SLOT)),
    if_true=require(
        Op.HASCLAIM(Spec.SECP256K1_VERIFIER, Op.ADDRESS, SIG_HASH)
    ),
    if_false=require(
        Op.HASCLAIM(Spec.LEANSPHINCS_VERIFIER, Op.SLOAD(PQ_SLOT), SIG_HASH)
    ),
) + Op.APPROVE(0, 0, Spec.APPROVE_EXECUTION_AND_PAYMENT)
"""Approve for the ECDSA key until a post-quantum key is stored."""

MIGRATE = (
    require(Op.EQ(Op.CALLER, Op.ADDRESS))
    + require(Op.ISZERO(Op.SLOAD(PQ_SLOT)))
    + Op.MSTORE(0, Op.ADDRESS)
    + Op.MSTORE(32, Op.CALLDATALOAD(32))
    + require(
        Op.HASCLAIM(
            Spec.LEANSPHINCS_VERIFIER, Op.CALLDATALOAD(0), Op.SHA3(0, 64)
        )
    )
    + Op.SSTORE(PQ_SLOT, Op.CALLDATALOAD(0))
    + require(Op.SETSELFDELEGATE(Op.CALLDATALOAD(32)))
    + Op.STOP
)
"""
`migrate(key, delegate)`: store a key that signed for this account and
delegate, then disable ECDSA.
"""

SELF_CHECK = (
    require(
        Op.HASCLAIM(Spec.LEANSPHINCS_VERIFIER, Op.SLOAD(PQ_SLOT), SIG_HASH)
    )
    + Op.EXTCODECOPY(Op.ADDRESS, 0, 0, 3)
    + require(Op.EQ(Op.SHR(232, Op.MLOAD(0)), int.from_bytes(ECDSA_DISABLED)))
    + Op.SSTORE(CHECKED_SLOT, 1)
    + Op.STOP
)
"""
Check that the stored key signed this transaction and that the account
now holds the ECDSA-disabled indicator.
"""

REDELEGATE = (
    require(Op.EQ(Op.CALLER, Op.ADDRESS))
    + require(Op.SETSELFDELEGATE(Op.CALLDATALOAD(0)))
    + Op.STOP
)
"""`redelegate(delegate)`, for the account itself."""

WALLET = Conditional(
    condition=Op.ISZERO(Op.CALLDATASIZE),
    if_true=VERIFY,
    if_false=Conditional(
        condition=Op.EQ(Op.CALLDATASIZE, 64),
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
verifies, one word redelegates, two words migrate, anything else is the
self check.
"""

RECORDER = Op.SSTORE(0, Op.CALLER) + Op.STOP
"""Code that stores its caller."""


def word(value: bytes) -> bytes:
    """Return `value` as a 32-byte calldata word."""
    return bytes(value).rjust(32, b"\0")


def retirement(account: EOA, wallet: Address) -> Transaction:
    """Return the transaction that retires `account`'s ECDSA key."""
    possession = Bytes(word(account) + word(wallet)).keccak256()
    return Transaction(
        sender=account,
        nonce=1,
        frames=[
            Frame.proof(account),
            Frame.proof(PQ_KEY, msg=possession),
            Frame.proof(PQ_KEY),
            Frame.verify(gas_limit=60_000),
            Frame.sender(
                data=word(bytes(PQ_KEY)) + word(wallet),
                flags=FrameFlag.ATOMIC_BATCH,
                gas_limit=200_000,
                state_gas_limit=200_000,
            ),
            Frame.sender(
                data=b"\x01", gas_limit=200_000, state_gas_limit=200_000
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
    possession = Bytes(word(account) + word(wallet)).keccak256()

    proofs = [Frame.proof(account), Frame.proof(PQ_KEY, msg=possession)]
    if self_check_passes:
        proofs.append(Frame.proof(PQ_KEY))
    tx = Transaction(
        sender=account,
        nonce=1,
        frames=[
            *proofs,
            Frame.verify(gas_limit=60_000),
            Frame.sender(
                data=word(bytes(PQ_KEY)) + word(wallet),
                flags=FrameFlag.ATOMIC_BATCH if atomic else 0,
                gas_limit=200_000,
                state_gas_limit=200_000,
            ),
            Frame.sender(
                data=b"\x01", gas_limit=200_000, state_gas_limit=200_000
            ),
        ],
    )

    if atomic and not self_check_passes:
        after = Account(code=ECDSA_ENABLED + wallet, storage={})
    else:
        after = Account(
            code=ECDSA_DISABLED + wallet,
            storage={
                PQ_SLOT: bytes(PQ_KEY),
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


@pytest.mark.with_all_typed_transactions(selector=lambda tx_type: tx_type != 6)
@pytest.mark.parametrize(
    "migrated",
    [pytest.param(True, marks=pytest.mark.exception_test), False],
)
def test_retired_key_signs_no_transaction(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
    sender: EOA,
    wallet: Address,
    typed_transaction: Transaction,
    migrated: bool,
) -> None:
    """
    Reject a transaction of any ECDSA-signed type that the retired key
    signs. The same transaction is valid for the account before.
    """
    recorder = pre.deploy_contract(code=RECORDER)
    tx = typed_transaction.copy(nonce=2 if migrated else 1, to=recorder)
    if migrated:
        tx.error = TransactionException.SENDER_NOT_EOA
        blocks = [
            Block(txs=[retirement(sender, wallet)]),
            Block(txs=[tx], exception=tx.error),
        ]
        recorded = Account(storage={})
    else:
        blocks = [Block(txs=[tx])]
        recorded = Account(storage={0: sender})
    blockchain_test(pre=pre, blocks=blocks, post={recorder: recorded})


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


@pytest.mark.parametrize("migrated", [True, False])
def test_retired_key_authorizes_no_delegation(
    blockchain_test: BlockchainTestFiller, pre: Alloc, migrated: bool
) -> None:
    """
    Skip an EIP-7702 authorization the ECDSA key signs once the key is
    retired. The same authorization redelegates the account before.
    """
    wallet = pre.deploy_contract(code=WALLET)
    other = pre.deploy_contract(code=Op.STOP)
    account = pre.fund_eoa(delegation=wallet)
    authorize = Transaction(
        sender=pre.fund_eoa(),
        to=other,
        gas_limit=200_000,
        authorization_list=[
            AuthorizationTuple(
                address=other, nonce=2 if migrated else 1, signer=account
            )
        ],
    )
    if migrated:
        txs = [retirement(account, wallet), authorize]
        code = ECDSA_DISABLED + wallet
    else:
        txs = [authorize]
        code = ECDSA_ENABLED + other
    blockchain_test(
        pre=pre,
        blocks=[Block(txs=txs)],
        post={account: Account(code=code)},
    )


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
        tx = call_as(account, 2, Frame.proof(PQ_KEY), data=word(next_wallet))
        post = {account: Account(code=ECDSA_DISABLED + next_wallet)}
    else:
        last_wallet = pre.deploy_contract(code=WALLET + Op.INVALID)
        tx = call_as(account, 2, Frame.proof(PQ_KEY), data=word(next_wallet))
        assert tx.frames is not None
        tx.frames.append(
            Frame.sender(
                data=word(last_wallet),
                gas_limit=200_000,
                state_gas_limit=200_000,
            )
        )
        post = {account: Account(code=ECDSA_DISABLED + last_wallet)}
    blockchain_test(
        pre=pre,
        blocks=[Block(txs=[retirement(account, wallet)]), Block(txs=[tx])],
        post=post,
    )
