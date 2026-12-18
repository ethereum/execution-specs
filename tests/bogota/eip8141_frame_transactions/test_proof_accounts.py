"""
Smart accounts authorized by the claims of `PROOF` frames, under
[EIP-8141: Frame Transaction](https://eips.ethereum.org/EIPS/eip-8141).

An account's code tests for a claim with `HASCLAIM`, naming the verifier,
key and `msg` it expects: its owner's key under the owner's verifier, over
the canonical signature hash to approve a transaction, or over a hash
bound to the account to attest it to a contract. The owner proves with any
verifier: the secp256k1 and leanSPHINCS protocol verifiers, or a contract
verifier, such as one of P-256 signatures.
"""

from dataclasses import dataclass
from typing import List, Optional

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
    DelegationDesignation,
    Fork,
    Frame,
    Hash,
    Initcode,
    LeanSphincsKey,
    Op,
    P256Signer,
    Signer,
    StateTestFiller,
    Storage,
    Transaction,
    TransactionException,
    compute_create2_address,
    compute_deterministic_create2_address,
)

from .helpers import fee_budget
from .proof_helpers import P256_CONTRACT_VERIFIER_CODE
from .spec import Spec, ref_spec_8141

REFERENCE_SPEC_GIT_PATH = ref_spec_8141.git_path
REFERENCE_SPEC_VERSION = ref_spec_8141.version

pytestmark = pytest.mark.valid_from("Bogota")

SLOT_EXECUTED = 0x01
"""Storage slot the body frame's target sets once it runs."""

BODY_CODE = Op.SSTORE(SLOT_EXECUTED, 1) + Op.STOP
"""Code of the contract the body frame calls, recording that it ran."""

INVALID_EXECUTION = TransactionException.TYPE_6_INVALID_FRAME_EXECUTION

ECRECOVER = Address(0x01)

CONTRACT_VERIFIER_GAS = 20_000
"""Execution budget of a contract verifier's proof frame."""

CONTRACT_VERIFIER_CODE = (
    Op.MSTORE(0, Op.CALLDATALOAD(32))
    + Op.MSTORE(32, Op.ADD(Op.SHR(248, Op.CALLDATALOAD(64)), 27))
    + Op.CALLDATACOPY(64, 65, 64)
    + Op.POP(Op.STATICCALL(Op.GAS, ECRECOVER, 0, 128, 0, 32))
    + Conditional(
        condition=Op.AND(
            Op.AND(Op.EQ(Op.CALLDATASIZE, 129), Op.EQ(Op.RETURNDATASIZE, 32)),
            Op.EQ(Op.MLOAD(0), Op.CALLDATALOAD(0)),
        ),
        if_true=Op.STOP,
        if_false=Op.REVERT(0, 0),
    )
)
"""
A contract verifier of secp256k1 signatures: it accepts the proof
`v || r || s` when the `ecrecover` precompile recovers `key` from it over
`msg`, within the pure context.
"""

DEPLOY_GAS = dict(gas_limit=1_000_000, state_gas_limit=2_000_000)
"""Budgets of the frame deploying an account."""

SALT = Hash(0)
"""Salt every account is deployed with."""

IS_VALID_SIGNATURE = 0x1626BA7E
"""Selector of `isValidSignature(bytes32,bytes)`."""

VALID = IS_VALID_SIGNATURE << 224
"""The word `isValidSignature` returns for a valid signature."""

ATTESTED = Hash(0xA77E57ED)
"""The hash a contract asks an account to attest."""

SENTINEL = 0xDEAD
SLOT_CALL_SUCCESS = 0x10
SLOT_RESULT = 0x11

CHECK_GAS = 50_000
"""Gas the checker gives `isValidSignature`, leaving it enough to record."""

CHECKER_CODE = (
    Op.CALLDATACOPY(0, 32, Op.SUB(Op.CALLDATASIZE, 32))
    + Op.SSTORE(
        SLOT_CALL_SUCCESS,
        Op.STATICCALL(
            CHECK_GAS,
            Op.CALLDATALOAD(0),
            0,
            Op.SUB(Op.CALLDATASIZE, 32),
            0x100,
            32,
        ),
    )
    + Op.SSTORE(SLOT_RESULT, Op.MLOAD(0x100))
    + Op.STOP
)
"""
A contract asking the account in its first calldata word whether a
signature is valid, with the rest of its calldata, and recording whether
the call succeeded and what it returned.
"""


@dataclass(frozen=True)
class Owner:
    """The key an account trusts, and the verifier that checks it."""

    signer: Signer
    verifier: Address

    @property
    def key(self) -> int:
        """The claim key, as `HASCLAIM` takes it."""
        return int.from_bytes(bytes(self.signer), "big")

    def proof(self, msg: Optional[Hash] = None) -> Frame:
        """
        Return the proof frame of the owner's signature of `msg`, the
        canonical signature hash when unset.
        """
        if self.verifier == self.signer.proof_verifier:
            return Frame.proof(self.signer, msg=msg)
        return Frame.proof(
            self.signer,
            msg=msg,
            target=self.verifier,
            gas_limit=CONTRACT_VERIFIER_GAS,
        )


SCHEMES = ["secp256k1", "p256", "leansphincs", "contract"]
"""The verifiers an owner proves with."""


def make_owner(scheme: str, pre: Alloc, seed: int) -> Owner:
    """Return the owner of `scheme`'s key that `seed` picks."""
    match scheme:
        case "secp256k1":
            return Owner(EOA(key=0x2000 + seed), Spec.SECP256K1_VERIFIER)
        case "p256":
            return Owner(
                P256Signer(0x3000 + seed),
                pre.deploy_contract(P256_CONTRACT_VERIFIER_CODE),
            )
        case "leansphincs":
            return Owner(
                LeanSphincsKey(bytes([seed]) * 32), Spec.LEANSPHINCS_VERIFIER
            )
        case "contract":
            return Owner(
                EOA(key=0x4000 + seed),
                pre.deploy_contract(CONTRACT_VERIFIER_CODE),
            )
        case _:
            raise ValueError(scheme)


def claim_holds(owner: Owner, msg: Bytecode | int) -> Bytecode:
    """
    Return code leaving whether the transaction proves that `owner`'s key
    authorizes `msg` under the owner's verifier.
    """
    return Op.HASCLAIM(owner.verifier, owner.key, msg)


def account_code(
    owner: Owner, scope: int = Spec.APPROVE_EXECUTION_AND_PAYMENT
) -> Bytecode:
    """
    Return the code of an account of `owner`.

    Without calldata, as a `VERIFY` frame calls it, it approves `scope`
    when the transaction proves the owner's claim over the canonical
    signature hash. With calldata, it answers
    `isValidSignature(hash, signature)`: valid when the transaction proves
    the owner's claim over `keccak256(ADDRESS || hash)`. It ignores
    `signature`, since the proof is in a proof frame.
    """
    approve = Conditional(
        condition=claim_holds(owner, Op.TXPARAM(Spec.TXPARAM_SIG_HASH)),
        if_true=Op.APPROVE(0, 0, scope),
        if_false=Op.REVERT(0, 0),
    )
    # Calldata: selector, hash, offset and length of `signature`.
    attest = (
        Op.MSTORE(0, Op.ADDRESS)
        + Op.MSTORE(32, Op.CALLDATALOAD(4))
        + Op.MSTORE(0, Op.MUL(claim_holds(owner, Op.SHA3(12, 52)), VALID))
        + Op.RETURN(0, 32)
    )
    return Conditional(
        condition=Op.CALLDATASIZE, if_true=attest, if_false=approve
    )


def attested_hash(account: Address, digest: Hash) -> Hash:
    """Return the hash the owner signs to attest `digest` to `account`."""
    return Hash(Bytes(bytes(account) + bytes(digest)).keccak256())


def is_valid_signature_call(account: Address, digest: Hash) -> Bytes:
    """
    Return the checker's calldata asking `account` whether it attests
    `digest`, with an empty `signature`.
    """
    return Bytes(
        bytes(account).rjust(32, b"\x00")
        + IS_VALID_SIGNATURE.to_bytes(4, "big")
        + bytes(digest)
        + (0x40).to_bytes(32, "big")
        + (0).to_bytes(32, "big")
    )


def forged_claim(owner: Owner, pre: Alloc, msg: Optional[Hash]) -> Frame:
    """
    Return a proof frame claiming `owner`'s key over `msg` under a
    contract verifier that accepts every proof.
    """
    return Frame.proof(
        key=bytes(owner.signer),
        msg=msg,
        proof=b"",
        target=pre.deploy_contract(Op.STOP),
        gas_limit=CONTRACT_VERIFIER_GAS,
    )


@pytest.mark.parametrize("sponsored", [False, True])
@pytest.mark.parametrize("scheme", SCHEMES)
def test_account_deploys_itself(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    scheme: str,
    sponsored: bool,
) -> None:
    """
    Deploy an account at its counterfactual address in its first frame
    transaction, after the owner's proof frame, and have it approve on
    the owner's claim.

    The address is the `CREATE2` address of code that embeds the owner's
    verifier and key, so an owner holding no secp256k1 key onboards with
    `[proof, deploy, self_verify]`. The proof frame runs before the
    account has code, so its verifier is a protocol verifier or another
    contract.
    Sponsored, the account has no prior balance and a payer's default
    code approves payment on its own proof frame.
    """
    owner = make_owner(scheme, pre, 1)
    scope = (
        Spec.APPROVE_EXECUTION
        if sponsored
        else Spec.APPROVE_EXECUTION_AND_PAYMENT
    )
    code = account_code(owner, scope)
    initcode = Initcode(deploy_code=code)
    factory = fork.deterministic_factory_contract_address()
    assert factory is not None
    sender = compute_create2_address(factory, SALT, initcode)
    target = pre.deploy_contract(BODY_CODE)
    deploy = Frame.default(
        target=factory, data=bytes(SALT) + bytes(initcode), **DEPLOY_GAS
    )

    balance = {"balance": 0} if sponsored else {}
    if sponsored:
        payer = pre.fund_eoa()
        frames = [
            owner.proof(),
            Frame.proof(payer),
            deploy,
            Frame.verify(flags=scope),
            Frame.verify(flags=Spec.APPROVE_PAYMENT, target=payer),
            Frame.sender(target=target),
        ]
    else:
        pre.fund_address(sender, 10**18)
        frames = [
            owner.proof(),
            deploy,
            Frame.verify(),
            Frame.sender(target=target),
        ]

    state_test(
        pre=pre,
        tx=Transaction(sender=sender, nonce=0, frames=frames),
        post={
            sender: Account(code=code, nonce=2, **balance),
            target: Account(storage={SLOT_EXECUTED: 1}),
        },
    )


def test_self_destructed_new_account_replays_its_transaction(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
    fork: Fork,
) -> None:
    """
    Include one sponsored frame transaction in two blocks: it deploys
    its sender, and the sender then self-destructs.

    The sender is created in the transaction, so `SELFDESTRUCT` deletes
    it and its nonce returns to zero. Nothing else binds the transaction
    to one inclusion: the proofs and the sponsor's approval hold again,
    so the same transaction is valid in the next block.
    """
    owner = make_owner("secp256k1", pre, 1)
    beneficiary = pre.fund_eoa(amount=1)
    approve = Conditional(
        condition=claim_holds(owner, Op.TXPARAM(Spec.TXPARAM_SIG_HASH)),
        if_true=Op.APPROVE(0, 0, Spec.APPROVE_EXECUTION),
        if_false=Op.REVERT(0, 0),
    )
    # A `VERIFY` frame calls the account without calldata.
    code = Conditional(
        condition=Op.CALLDATASIZE,
        if_true=Op.SELFDESTRUCT(beneficiary),
        if_false=approve,
    )
    initcode = Initcode(deploy_code=code)
    factory = fork.deterministic_factory_contract_address()
    assert factory is not None
    sender = compute_create2_address(factory, SALT, initcode)
    counter = pre.deploy_contract(
        Op.SSTORE(SLOT_EXECUTED, Op.ADD(Op.SLOAD(SLOT_EXECUTED), 1)) + Op.STOP
    )
    payer = pre.fund_eoa()

    tx = Transaction(
        sender=sender,
        nonce=0,
        frames=[
            owner.proof(),
            Frame.proof(payer),
            Frame.default(
                target=factory,
                data=bytes(SALT) + bytes(initcode),
                **DEPLOY_GAS,
            ),
            Frame.verify(flags=Spec.APPROVE_EXECUTION),
            Frame.verify(flags=Spec.APPROVE_PAYMENT, target=payer),
            Frame.sender(target=counter),
            Frame.sender(target=sender, data=b"\x01"),
        ],
    )

    blockchain_test(
        pre=pre,
        blocks=[Block(txs=[tx]), Block(txs=[tx])],
        post={
            sender: Account.NONEXISTENT,
            # Each inclusion counts once.
            counter: Account(storage={SLOT_EXECUTED: 2}),
        },
    )


SELF_DESTRUCT_POINTS = ["sender_frame", "deploy_frame", "constructor"]


@dataclass
class SelfDestructingSender:
    """A sender its own transaction deploys and then destroys."""

    address: Address
    deployer: Address
    initcode: Initcode
    self_destruct_frames: List[Frame]

    def deploy_frame(self) -> Frame:
        """Return the frame that creates the sender, at one address."""
        return Frame.default(
            target=self.deployer,
            data=bytes(SALT) + bytes(self.initcode),
            **DEPLOY_GAS,
        )


def self_destructing_sender(
    pre: Alloc,
    fork: Fork,
    self_destruct_in: str,
    approve: Bytecode,
    beneficiary: Address | Bytecode,
) -> SelfDestructingSender:
    """
    Return a sender whose code runs `approve` and that sends its balance
    to `beneficiary` as it self-destructs in `self_destruct_in`.
    """
    factory = fork.deterministic_factory_contract_address()
    assert factory is not None
    deployer = factory
    # A `VERIFY` frame calls the account without calldata.
    initcode = Initcode(
        deploy_code=Conditional(
            condition=Op.CALLDATASIZE,
            if_true=Op.SELFDESTRUCT(beneficiary),
            if_false=approve,
        )
    )
    self_destruct_frames = []
    match self_destruct_in:
        case "sender_frame":
            # After the prefix the public mempool validates.
            self_destruct_frames = [Frame.sender(data=b"\x01")]
        case "deploy_frame":
            # Deploy the account as the factory does, then call it with
            # calldata.
            deployer = pre.deploy_contract(
                Op.CALLDATACOPY(0, 32, Op.SUB(Op.CALLDATASIZE, 32))
                + Op.CALL(
                    address=Op.CREATE2(
                        0, 0, Op.SUB(Op.CALLDATASIZE, 32), Op.CALLDATALOAD(0)
                    ),
                    args_size=1,
                )
                + Op.STOP
            )
        case "constructor":
            # The deployed code holds no `SELFDESTRUCT`: the constructor
            # reaches it through `DELEGATECALL`.
            killer = pre.deploy_contract(Op.SELFDESTRUCT(beneficiary))
            initcode = Initcode(
                deploy_code=approve,
                initcode_prefix=Op.POP(Op.DELEGATECALL(address=killer)),
            )
        case _:
            raise ValueError(self_destruct_in)
    return SelfDestructingSender(
        address=compute_create2_address(deployer, SALT, initcode),
        deployer=deployer,
        initcode=initcode,
        self_destruct_frames=self_destruct_frames,
    )


SLOT_PAID_RUNS = 0x01
"""Slot counting the copies that left the payer poorer than before."""

SLOT_LAST_BALANCE = 0x02
"""Slot holding the payer's balance the previous check found."""


@pytest.mark.execute(
    pytest.mark.skip(
        reason="a node takes each transaction hash once, so not every "
        "copy can land"
    )
)
@pytest.mark.parametrize("sponsor", ["eoa", "reference_paymaster"])
@pytest.mark.parametrize("self_destruct_in", SELF_DESTRUCT_POINTS)
def test_self_destructed_sender_replays_sponsored_transaction(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
    fork: Fork,
    sponsor: str,
    self_destruct_in: str,
) -> None:
    """
    Include one sponsored frame transaction three times, in two blocks:
    it deploys its sender, and the sender then self-destructs.

    The sender is created in the transaction, so `SELFDESTRUCT` deletes
    it and its nonce returns to zero. Only the payer proves a claim, and
    its proof and approval hold again, so the same transaction is valid
    again, even in the same block, and the payer pays each time.
    """
    funding = 10**18
    beneficiary = pre.fund_eoa(amount=1)
    sender = self_destructing_sender(
        pre,
        fork,
        self_destruct_in,
        # No claim: only the payer proves one, so nobody signs for the
        # sender.
        approve=Op.APPROVE(0, 0, Spec.APPROVE_EXECUTION),
        beneficiary=beneficiary,
    )

    payer: Address
    match sponsor:
        case "eoa":
            payer = pre.fund_eoa(amount=funding)
            payer_proof = Frame.proof(payer)
        case "reference_paymaster":
            # Pays on its owner's claim over the signature hash, which
            # every copy of the transaction carries.
            owner = make_owner("secp256k1", pre, 1)
            payer = pre.deploy_contract(
                paymaster_code(predeploy_pay_helper(pre, fork)),
                storage={SLOT_PAYMASTER_OWNER: owner.signer},
                balance=funding,
            )
            payer_proof = owner.proof()
        case _:
            raise ValueError(sponsor)

    tx = Transaction(
        sender=sender.address,
        nonce=0,
        frames=[
            payer_proof,  # The transaction's only claim.
            # Creates the sender, at the same address in every copy.
            sender.deploy_frame(),
            Frame.verify(flags=Spec.APPROVE_EXECUTION),
            # Raises the sender's nonce, which its deletion resets.
            Frame.verify(flags=Spec.APPROVE_PAYMENT, target=payer),
            *sender.self_destruct_frames,
        ],
    )

    # Counts a copy when the payer is poorer than at the check before
    # it, or than its funding. A copy's own frames would run before its
    # settlement, so a transaction of its own reads the settled balance.
    witness = pre.deploy_contract(
        Op.SSTORE(
            SLOT_PAID_RUNS,
            Op.ADD(
                Op.SLOAD(SLOT_PAID_RUNS),
                Op.LT(Op.BALANCE(payer), Op.SLOAD(SLOT_LAST_BALANCE)),
            ),
        )
        + Op.SSTORE(SLOT_LAST_BALANCE, Op.BALANCE(payer))
        + Op.STOP,
        storage={SLOT_LAST_BALANCE: funding},
    )
    checker = pre.fund_eoa()

    def check() -> Transaction:
        return Transaction(sender=checker, to=witness, gas_limit=1_000_000)

    witness_storage = Storage()
    witness_storage[SLOT_PAID_RUNS] = 3
    witness_storage.set_expect_any(SLOT_LAST_BALANCE)
    blockchain_test(
        pre=pre,
        # The second copy in a block finds the sender deleted by the first.
        blocks=[
            Block(txs=[tx, check()]),
            Block(txs=[tx, check(), tx, check()]),
        ],
        post={
            sender.address: Account.NONEXISTENT,
            # Each of the three copies left the payer poorer.
            witness: Account(storage=witness_storage),
        },
    )


@pytest.mark.execute(
    pytest.mark.skip(
        reason="a node takes each transaction hash once, so not every "
        "copy can land"
    )
)
@pytest.mark.parametrize(
    "self_destruct_in,beneficiary_is_sender,short_by",
    [
        *[
            pytest.param(
                point,
                True,
                short_by,
                id=f"{point}-beneficiary_is_sender-{funding}",
                marks=pytest.mark.exception_test if short_by else (),
            )
            for point in SELF_DESTRUCT_POINTS
            for short_by, funding in [(0, "exact"), (1, "one_wei_short")]
        ],
        # Naming another beneficiary before paying leaves even the first
        # copy unable to pay, so only the latest point shows what stops
        # the second.
        pytest.param(
            "sender_frame",
            False,
            0,
            id="sender_frame-other_beneficiary",
            marks=pytest.mark.exception_test,
        ),
    ],
)
def test_self_destructed_sender_pays_for_its_own_replay(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
    fork: Fork,
    self_destruct_in: str,
    beneficiary_is_sender: bool,
    short_by: int,
) -> None:
    """
    Include one self-paid frame transaction more than once: it deploys
    its sender, which pays for it and self-destructs.

    The deleted sender's nonce returns to zero, and EIP-8246 leaves it
    its balance. Naming itself as beneficiary it keeps what it did not
    pay, so with no sponsor the same transaction is valid again, even in
    the same block, for as long as that balance lasts. Naming another,
    it is left with nothing: its balance, not its nonce, stops the
    second copy.
    """
    owner = make_owner("secp256k1", pre, 1)
    other = None if beneficiary_is_sender else pre.fund_eoa(amount=1)
    sender = self_destructing_sender(
        pre,
        fork,
        self_destruct_in,
        approve=Conditional(
            condition=claim_holds(owner, Op.TXPARAM(Spec.TXPARAM_SIG_HASH)),
            if_true=Op.APPROVE(0, 0, Spec.APPROVE_EXECUTION_AND_PAYMENT),
            if_false=Op.REVERT(0, 0),
        ),
        beneficiary=Op.ADDRESS if other is None else other,
    )

    frames = [
        owner.proof(),  # The transaction's only claim.
        sender.deploy_frame(),
        Frame.verify(),
        *sender.self_destruct_frames,
    ]
    # With a budget of exactly the base fee and a tip per gas as large
    # as the budget, the tip takes all the base fee leaves: each copy
    # costs exactly `max_cost`.
    max_cost = fee_budget(fork, sender.address, frames).required_max_fee
    # Three copies, or one wei short of them. The third is the second
    # in its block.
    funding = 3 * max_cost - short_by
    pre.fund_address(sender.address, funding)

    def signed_copy(
        error: Optional[TransactionException] = None,
    ) -> Transaction:
        return Transaction(
            sender=sender.address,
            nonce=0,
            frames=list(frames),
            max_fee=max_cost,
            max_priority_fee_per_gas=max_cost,
            error=error,
        )

    # If the account stopped being deleted (EIP-6780 per frame, EIPs PR
    # 12898, or a `SELFDESTRUCT` that never deletes `tx.sender`), it
    # would keep its code and nonce, and the second copy would fail with
    # `NONCE_MISMATCH_TOO_LOW`.
    blocks = [Block(txs=[signed_copy()])]
    post: dict[Address, Account | None]
    if other is not None:
        blocks.append(
            Block(
                txs=[signed_copy(INVALID_EXECUTION)],
                exception=INVALID_EXECUTION,
            )
        )
        post = {
            sender.address: Account.NONEXISTENT,
            other: Account(balance=1 + funding - max_cost),
        }
    elif short_by == 0:
        # The second copy in a block finds the sender deleted by the
        # first, and the last copy spends its last wei.
        blocks.append(Block(txs=[signed_copy(), signed_copy()]))
        post = {sender.address: Account.NONEXISTENT}
    elif short_by == 1:
        blocks.append(
            Block(
                txs=[signed_copy(), signed_copy(INVALID_EXECUTION)],
                exception=INVALID_EXECUTION,
            )
        )
        post = {
            # Deleted, yet left with all it did not pay.
            sender.address: Account(
                nonce=0, code=b"", balance=funding - max_cost
            ),
        }
    else:
        raise ValueError(short_by)

    blockchain_test(pre=pre, blocks=blocks, post=post)


@pytest.mark.exception_test
@pytest.mark.parametrize("forger", ["other_key", "other_verifier"])
@pytest.mark.parametrize("scheme", SCHEMES)
def test_account_rejects_other_claims(
    state_test: StateTestFiller,
    pre: Alloc,
    scheme: str,
    forger: str,
) -> None:
    """
    Reject an account's transaction whose proof frame holds but is not
    its owner's claim: a valid proof by another key of the same verifier,
    or the owner's key under a verifier that accepts every proof. A
    claim proves nothing until its verifier is known to be sound.
    """
    owner = make_owner(scheme, pre, 1)
    sender = pre.deploy_contract(account_code(owner), balance=10**18)
    target = pre.deploy_contract(BODY_CODE)
    if forger == "other_key":
        proof = make_owner(scheme, pre, 2).proof()
    else:
        proof = forged_claim(owner, pre, None)

    tx = Transaction(
        sender=sender,
        nonce=1,
        frames=[proof, Frame.verify(), Frame.sender(target=target)],
        error=INVALID_EXECUTION,
    )
    state_test(
        pre=pre,
        tx=tx,
        post={
            sender: Account(nonce=1, balance=10**18),
            target: Account(storage={}),
        },
    )


@pytest.mark.parametrize(
    "scheme,case",
    [
        *[(scheme, "valid") for scheme in SCHEMES],
        *[
            ("leansphincs", case)
            for case in [
                "other_hash",
                "other_account",
                "other_key",
                "other_verifier",
                "sig_hash_claim",
            ]
        ],
    ],
)
def test_account_attests_hash(
    state_test: StateTestFiller,
    pre: Alloc,
    scheme: str,
    case: str,
) -> None:
    """
    Attest a hash from an account, EIP-1271 style, to a contract that a
    relayer's transaction calls: the account tests for the claim its
    `isValidSignature` asks about with `HASCLAIM`, at call depth 1 of a
    `SENDER` frame.

    Only the owner's claim, under the owner's verifier, over the hash
    bound to the account is valid. A claim over the canonical signature
    hash is a claim over that hash, not over the attested one.
    """
    owner = make_owner(scheme, pre, 1)
    account = pre.deploy_contract(account_code(owner))
    queried, asked = account, ATTESTED
    attestation_msg: Optional[Hash] = attested_hash(account, ATTESTED)
    signer = owner
    expected = {SLOT_CALL_SUCCESS: 1, SLOT_RESULT: 0}
    match case:
        case "valid":
            expected[SLOT_RESULT] = VALID
        case "other_hash":
            asked = Hash(int.from_bytes(ATTESTED, "big") + 1)
        case "other_account":
            queried = pre.deploy_contract(account_code(owner))
        case "other_key":
            signer = make_owner(scheme, pre, 2)
        case "sig_hash_claim":
            attestation_msg = None
        case "other_verifier":
            pass
        case _:
            raise ValueError(case)
    if case == "other_verifier":
        attestation = forged_claim(owner, pre, attestation_msg)
    else:
        attestation = signer.proof(attestation_msg)

    checker = pre.deploy_contract(
        CHECKER_CODE,
        storage={SLOT_CALL_SUCCESS: SENTINEL, SLOT_RESULT: SENTINEL},
    )
    relayer = pre.fund_eoa()
    tx = Transaction(
        sender=relayer,
        frames=[
            Frame.proof(relayer),
            attestation,
            Frame.verify(),
            Frame.sender(
                target=checker,
                data=is_valid_signature_call(queried, asked),
            ),
        ],
    )
    state_test(pre=pre, tx=tx, post={checker: Account(storage=expected)})


@pytest.mark.parametrize(
    "scheme,proof",
    [
        *[(scheme, "owner") for scheme in SCHEMES],
        pytest.param(
            "leansphincs", "eoa_key", marks=pytest.mark.exception_test
        ),
    ],
)
def test_eoa_migrates_to_account(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
    scheme: str,
    proof: str,
) -> None:
    """
    Migrate a secp256k1 EOA to an account of another owner by delegating
    it to the account's code with EIP-7702, then send a frame transaction
    from it.

    The delegated code, not the default code, runs the EOA's `VERIFY`
    frame: it approves the owner's claim, and rejects the EOA's own
    secp256k1 proof that the default code would have approved.
    """
    owner = make_owner(scheme, pre, 1)
    code = account_code(owner)
    implementation = pre.deploy_contract(code)
    eoa = pre.fund_eoa()
    target = pre.deploy_contract(BODY_CODE)
    delegation = Transaction(
        sender=eoa,
        nonce=0,
        to=eoa,
        gas_limit=1_000_000,
        authorization_list=[
            AuthorizationTuple(address=implementation, nonce=1, signer=eoa)
        ],
    )
    valid = proof == "owner"
    frame_tx = Transaction(
        sender=eoa,
        nonce=2,
        frames=[
            owner.proof() if valid else Frame.proof(eoa),
            Frame.verify(),
            Frame.sender(target=target),
        ],
        error=None if valid else INVALID_EXECUTION,
    )
    blockchain_test(
        pre=pre,
        blocks=[
            Block(txs=[delegation]),
            Block(
                txs=[frame_tx],
                exception=None if valid else INVALID_EXECUTION,
            ),
        ],
        post={
            eoa: Account(
                code=DelegationDesignation.ECDSA_ENABLED.designate(
                    implementation
                ),
                nonce=3 if valid else 2,
            ),
            target: Account(storage={SLOT_EXECUTED: 1} if valid else {}),
        },
    )


THRESHOLD = 2
"""Signers a threshold account needs, of the three it trusts."""


def threshold_account_code(owners: List[Owner]) -> Bytecode:
    """
    Return the code of an account that approves when at least `THRESHOLD`
    of `owners` prove their claim over the canonical signature hash.

    It tests for each owner's claim once, so it counts signers and not
    proof frames.
    """
    signers = Bytecode()
    for position, owner in enumerate(owners):
        signers += claim_holds(owner, Op.TXPARAM(Spec.TXPARAM_SIG_HASH))
        if position:
            signers += Op.ADD
    return Conditional(
        condition=Op.GT(signers, THRESHOLD - 1),
        if_true=Op.APPROVE(0, 0, Spec.APPROVE_EXECUTION_AND_PAYMENT),
        if_false=Op.REVERT(0, 0),
    )


@pytest.mark.parametrize(
    "signers",
    [
        pytest.param([0, 1], id="two_signers"),
        pytest.param([2, 0], id="two_other_signers"),
        pytest.param([0, 1, 2], id="three_signers"),
        pytest.param([1], id="one_signer", marks=pytest.mark.exception_test),
        pytest.param(
            [1, 1], id="one_signer_twice", marks=pytest.mark.exception_test
        ),
    ],
)
def test_threshold_account_counts_signers(
    state_test: StateTestFiller,
    pre: Alloc,
    signers: List[int],
) -> None:
    """
    Authorize a 2-of-3 account that tests for each owner's claim with
    `HASCLAIM`: two owners' proof frames meet the threshold, and two
    proof frames of the same owner do not, since they prove one claim.
    """
    owners = [
        make_owner(scheme, pre, 1)
        for scheme in ("secp256k1", "p256", "contract")
    ]
    sender = pre.deploy_contract(
        threshold_account_code(owners), balance=10**18
    )
    target = pre.deploy_contract(BODY_CODE)
    valid = len(set(signers)) >= THRESHOLD
    tx = Transaction(
        sender=sender,
        nonce=1,
        frames=[
            *[owners[signer].proof() for signer in signers],
            Frame.verify(),
            Frame.sender(target=target),
        ],
        error=None if valid else INVALID_EXECUTION,
    )
    state_test(
        pre=pre,
        tx=tx,
        post={
            sender: Account(nonce=2 if valid else 1),
            target: Account(storage={SLOT_EXECUTED: 1} if valid else {}),
        },
    )


SLOT_PAYMASTER_OWNER = 0
"""Storage slot of the paymaster holding its owner's address."""

INVALID_PROOF = 0x09BDE339
"""Selector of the `InvalidProof()` error the pay helper reverts with."""

PAY_HELPER_CODE = Conditional(
    # The word pushed first is a placeholder for the helper's own
    # address, which its constructor writes.
    condition=Op.EQ(Op.ADDRESS, Op.PUSH32(0)),
    if_true=Op.REVERT(0, 0),
    if_false=Conditional(
        condition=Op.EQ(Op.CALLDATASIZE, 64),
        if_true=Conditional(
            condition=Op.HASCLAIM(
                Op.CALLDATALOAD(32),
                Op.CALLDATALOAD(0),
                Op.TXPARAM(Spec.TXPARAM_SIG_HASH),
            ),
            if_true=Op.APPROVE(0, 0, Spec.APPROVE_PAYMENT),
            if_false=Op.MSTORE(0, Op.SHL(224, INVALID_PROOF))
            + Op.REVERT(0, 4),
        ),
        if_false=Op.REVERT(0, 0),
    ),
)
"""
The pay path of the EIP's reference paymaster, the logic of
`assets/eip-8141/CanonicalPaymasterPay.yul`: called through
`DELEGATECALL` with `owner || verifier`, it approves the calling paymaster
as payer when the transaction proves the owner's claim over the canonical
signature hash, and it refuses a direct call.
"""

SELF_PLACEHOLDER = slice(1, 33)
"""Where `PAY_HELPER_CODE` holds the helper's own address."""

assert bytes(PAY_HELPER_CODE)[0] == Op.PUSH32.int()
assert bytes(PAY_HELPER_CODE)[SELF_PLACEHOLDER] == bytes(32)


def pay_helper_initcode() -> Bytes:
    """
    Return the pay helper's initcode: its constructor writes the address
    it is deployed at over the placeholder, as the Yul's `setimmutable`
    does.
    """
    runtime = bytes(PAY_HELPER_CODE)

    def constructor(runtime_offset: int) -> Bytecode:
        return (
            Op.CODECOPY(0, runtime_offset, len(runtime))
            + Op.MSTORE(SELF_PLACEHOLDER.start, Op.ADDRESS)
            + Op.RETURN(0, len(runtime))
        )

    runtime_offset = len(constructor(0xFF))
    assert len(constructor(runtime_offset)) == runtime_offset
    return Bytes(bytes(constructor(runtime_offset)) + runtime)


def paymaster_code(pay_helper: Address) -> Bytecode:
    """
    Return the code of a paymaster as the `receive` function of
    `assets/eip-8141/CanonicalPaymaster.sol` behaves: a call with value
    deposits, and a call without is the pay frame, passed on to
    `pay_helper` with the stored owner and the secp256k1 verifier.
    """
    pay = (
        Op.MSTORE(0, Op.SLOAD(SLOT_PAYMASTER_OWNER))
        + Op.MSTORE(32, Spec.SECP256K1_VERIFIER)
        + Conditional(
            condition=Op.DELEGATECALL(
                gas=Op.GAS, address=pay_helper, args_offset=0, args_size=64
            ),
            if_true=Op.STOP,
            if_false=Op.RETURNDATACOPY(0, 0, Op.RETURNDATASIZE)
            + Op.REVERT(0, Op.RETURNDATASIZE),
        )
    )
    return Conditional(condition=Op.CALLVALUE, if_true=Op.STOP, if_false=pay)


PAY_HELPER_SALT = Hash(1)
"""
Salt of a pay helper deployed before the test, apart from the helper a
transaction deploys with `SALT`.
"""


def predeploy_pay_helper(pre: Alloc, fork: Fork) -> Address:
    """Deploy the pay helper before the test, as its constructor would."""
    initcode = pay_helper_initcode()
    pay_helper = compute_deterministic_create2_address(
        salt=PAY_HELPER_SALT, initcode=initcode, fork=fork
    )
    code = bytearray(bytes(PAY_HELPER_CODE))
    code[SELF_PLACEHOLDER] = Hash(pay_helper, left_padding=True)
    deployed = pre.deterministic_deploy_contract(
        deploy_code=Bytes(bytes(code)),
        salt=PAY_HELPER_SALT,
        initcode=initcode,
    )
    assert deployed == pay_helper
    return pay_helper


@pytest.mark.parametrize(
    "case",
    [
        pytest.param("owner_proof"),
        pytest.param("no_owner_proof", marks=pytest.mark.exception_test),
        pytest.param("other_key", marks=pytest.mark.exception_test),
        pytest.param("other_msg", marks=pytest.mark.exception_test),
        pytest.param("other_verifier", marks=pytest.mark.exception_test),
        pytest.param("direct_call", marks=pytest.mark.exception_test),
    ],
)
def test_reference_paymaster_pay_path(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    case: str,
) -> None:
    """
    Sponsor a transaction through the pay path of the EIP's reference
    paymaster, which approves payment on its owner's secp256k1 claim
    over the canonical signature hash and on nothing else.

    The transaction deploys the pay helper, so the helper's constructor
    runs. The helper holds a balance of its own, which a pay frame
    calling it directly cannot spend.
    """
    owner = make_owner("secp256k1", pre, 1)
    initcode = pay_helper_initcode()
    factory = fork.deterministic_factory_contract_address()
    assert factory is not None
    pay_helper = compute_create2_address(factory, SALT, initcode)
    pre.fund_address(pay_helper, 10**18)
    paymaster = pre.deploy_contract(
        paymaster_code(pay_helper),
        storage={SLOT_PAYMASTER_OWNER: owner.signer},
        balance=10**18,
    )
    sender = pre.fund_eoa()
    target = pre.deploy_contract(BODY_CODE)

    pay = Frame.verify(flags=Spec.APPROVE_PAYMENT, target=paymaster)
    owner_proofs = [owner.proof()]
    match case:
        case "owner_proof":
            pass
        case "no_owner_proof":
            owner_proofs = []
        case "other_key":
            owner_proofs = [make_owner("secp256k1", pre, 2).proof()]
        case "other_msg":
            owner_proofs = [owner.proof(ATTESTED)]
        case "other_verifier":
            owner_proofs = [forged_claim(owner, pre, None)]
        case "direct_call":
            pay = Frame.verify(
                flags=Spec.APPROVE_PAYMENT,
                target=pay_helper,
                data=bytes(Hash(owner.key))
                + bytes(Hash(Spec.SECP256K1_VERIFIER, left_padding=True)),
            )
        case _:
            raise ValueError(case)
    valid = case == "owner_proof"

    tx = Transaction(
        sender=sender,
        frames=[
            Frame.proof(sender),
            *owner_proofs,
            Frame.default(
                target=factory,
                data=bytes(SALT) + bytes(initcode),
                **DEPLOY_GAS,
            ),
            Frame.verify(flags=Spec.APPROVE_EXECUTION),
            pay,
            Frame.sender(target=target),
        ],
        error=None if valid else INVALID_EXECUTION,
    )
    deployed = bytearray(bytes(PAY_HELPER_CODE))
    deployed[SELF_PLACEHOLDER] = Hash(pay_helper, left_padding=True)
    post = {
        sender: Account(nonce=int(valid), balance_change=0),
        target: Account(storage={SLOT_EXECUTED: 1} if valid else {}),
        # Neither the sender nor the helper paid, so the paymaster did.
        pay_helper: Account(
            code=bytes(deployed) if valid else b"", balance=10**18
        ),
    }
    state_test(pre=pre, tx=tx, post=post)
