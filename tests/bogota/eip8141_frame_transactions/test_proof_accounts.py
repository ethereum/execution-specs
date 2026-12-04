"""
Smart accounts authorized by the claims of `PROOF` frames, under
[EIP-8141: Frame Transaction](https://eips.ethereum.org/EIPS/eip-8141).

An account's code reads a claim with `PROOFPARAM` and trusts it only when
its verifier, key and `msg` are the ones it expects: its owner's key under
the owner's verifier, over the canonical signature hash to approve a
transaction, or over a hash bound to the account to attest it to a
contract. The owner proves with any verifier: the secp256k1, P-256 and
leanSPHINCS verifier precompiles, or a contract verifier.
"""

from dataclasses import dataclass
from typing import Optional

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
    Fork,
    Frame,
    Hash,
    Initcode,
    LeanSphincsKey,
    Op,
    P256Signer,
    Signer,
    StateTestFiller,
    Transaction,
    TransactionException,
    compute_create2_address,
)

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
        """The claim key, as `PROOFPARAM` pushes it."""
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
            return Owner(P256Signer(0x3000 + seed), Spec.P256_VERIFIER)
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


def claim_holds(
    owner: Owner, index: Bytecode | int, msg: Bytecode | int
) -> Bytecode:
    """
    Return code leaving whether proof frame `index` claims that `owner`'s
    key authorizes `msg` under the owner's verifier.
    """
    return Op.AND(
        Op.AND(
            Op.EQ(
                Op.PROOFPARAM(index, Spec.PROOFPARAM_VERIFIER),
                owner.verifier,
            ),
            Op.EQ(Op.PROOFPARAM(index, Spec.PROOFPARAM_KEY), owner.key),
        ),
        Op.EQ(Op.PROOFPARAM(index, Spec.PROOFPARAM_MSG), msg),
    )


def account_code(
    owner: Owner, scope: int = Spec.APPROVE_EXECUTION_AND_PAYMENT
) -> Bytecode:
    """
    Return the code of an account of `owner`.

    Without calldata, as a `VERIFY` frame calls it, it approves `scope`
    when proof frame 0 is the owner's claim over the canonical signature
    hash. With calldata, it answers `isValidSignature(hash, signature)`,
    whose `signature` is the index of a proof frame: valid when that
    frame is the owner's claim over `keccak256(ADDRESS || hash)`.
    """
    approve = Conditional(
        condition=claim_holds(owner, 0, 0),
        if_true=Op.APPROVE(0, 0, scope),
        if_false=Op.REVERT(0, 0),
    )
    # Calldata: selector, hash, offset and length of `signature`, index.
    attest = (
        Op.MSTORE(0, Op.ADDRESS)
        + Op.MSTORE(32, Op.CALLDATALOAD(4))
        + Op.MSTORE(
            0,
            Op.MUL(
                claim_holds(owner, Op.CALLDATALOAD(100), Op.SHA3(12, 52)),
                VALID,
            ),
        )
        + Op.RETURN(0, 32)
    )
    return Conditional(
        condition=Op.CALLDATASIZE, if_true=attest, if_false=approve
    )


def attested_hash(account: Address, digest: Hash) -> Hash:
    """Return the hash the owner signs to attest `digest` to `account`."""
    return Hash(Bytes(bytes(account) + bytes(digest)).keccak256())


def is_valid_signature_call(
    account: Address, digest: Hash, index: int
) -> Bytes:
    """
    Return the checker's calldata asking `account` whether proof frame
    `index` signs `digest`.
    """
    return Bytes(
        bytes(account).rjust(32, b"\x00")
        + IS_VALID_SIGNATURE.to_bytes(4, "big")
        + bytes(digest)
        + (0x40).to_bytes(32, "big")
        + (32).to_bytes(32, "big")
        + index.to_bytes(32, "big")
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
    account has code, so its verifier is a precompile or another contract.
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
                "not_a_proof_frame",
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
    relayer's transaction calls: the account reads the claim of the proof
    frame its `isValidSignature` names with `PROOFPARAM`, at call depth 1
    of a `SENDER` frame.

    Only the owner's claim, under the owner's verifier, over the hash
    bound to the account is valid. A claim over the canonical signature
    hash reads as a zero `msg`, and an index naming a frame that is not a
    proof frame halts `PROOFPARAM`, failing the call.
    """
    owner = make_owner(scheme, pre, 1)
    account = pre.deploy_contract(account_code(owner))
    queried, asked, index = account, ATTESTED, 1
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
        case "not_a_proof_frame":
            index = 2
            expected = {SLOT_CALL_SUCCESS: 0, SLOT_RESULT: 0}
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
                data=is_valid_signature_call(queried, asked, index),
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
                code=b"\xef\x01\x00" + bytes(implementation),
                nonce=3 if valid else 2,
            ),
            target: Account(storage={SLOT_EXECUTED: 1} if valid else {}),
        },
    )
