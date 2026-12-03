"""
Tests for the `PROOF` frames of
[EIP-8141: Frame Transaction](https://eips.ethereum.org/EIPS/eip-8141).

A proof frame leads the frame list and proves a claim
`(verifier, key, msg)`: its verifier, the frame's resolved target, is
called in the pure context with `key || msg || proof`, the canonical
signature hash standing in for a zero `msg`. The transaction is invalid
unless every claim holds, and each proof frame is charged its full
execution budget.
"""

from typing import Dict, Iterator, List, Tuple

import pytest
from _pytest.mark.structures import ParameterSet
from execution_testing import (
    EOA,
    Account,
    Address,
    Alloc,
    Block,
    BlockchainTestFiller,
    Bytecode,
    Bytes,
    Conditional,
    Environment,
    Fork,
    Frame,
    FrameFlag,
    GasFee,
    Hash,
    Op,
    Opcode,
    StateTestFiller,
    Transaction,
    TransactionException,
    TransactionTestFiller,
)
from execution_testing.base_types import HexNumber

from .helpers import APPROVE_ALL
from .proof_helpers import (
    DIGEST,
    LEANSPHINCS_PUBLIC_KEY,
    LEANSPHINCS_SIGNATURE,
    P256_QY,
    P256_S,
    P256_SIGNATURE,
    P256_SIGNER,
    SECP256K1_NON_RESIDUE_R,
    SECP256K1N,
    SECP256R1N,
    SECP256R1P,
    high_s_complement,
    p256_digest_proof,
    p256_half_order_proof,
    p256_key,
    secp256k1_half_order_proof,
    tampered_secp256k1,
)
from .spec import Spec, ref_spec_8141

REFERENCE_SPEC_GIT_PATH = ref_spec_8141.git_path
REFERENCE_SPEC_VERSION = ref_spec_8141.version

pytestmark = pytest.mark.valid_from("Bogota")

SLOT_EXECUTED = 0x01
"""Storage slot the body frame's target sets once it runs."""

INVALID_FORMAT = TransactionException.TYPE_6_INVALID_FRAME_FORMAT
INVALID_EXECUTION = TransactionException.TYPE_6_INVALID_FRAME_EXECUTION

PRECOMPILE_ENTRY_GAS = 100
"""
A verifier precompile's warm access in the proof frame's access sets.
A contract verifier's is the fork's cold account access.
"""

VERIFIER_GAS: Dict[Address, int] = {
    Spec.SECP256K1_VERIFIER: Spec.SECP256K1_VERIFIER_GAS,
    Spec.P256_VERIFIER: Spec.P256_VERIFIER_GAS,
    Spec.LEANSPHINCS_VERIFIER: Spec.LEANSPHINCS_VERIFIER_GAS,
}


BODY_CODE = Op.SSTORE(SLOT_EXECUTED, 1) + Op.STOP
"""Code of the contract the body frame calls, recording that it ran."""

RECORDER_BUDGET = dict(gas_limit=1_000_000, state_gas_limit=4_000_000)
"""Budgets of a body frame recording many storage slots."""


def body_target(pre: Alloc) -> Address:
    """Deploy the contract the body frame calls, recording that it ran."""
    return pre.deploy_contract(code=BODY_CODE)


def body(target: Address) -> Frame:
    """Return the body frame calling `target`."""
    return Frame.sender(target=target, code=BODY_CODE)


def proving_tx(
    sender: EOA,
    target: Address,
    proofs: List[Frame],
    **kwargs: object,
) -> Transaction:
    """
    Return `sender`'s transaction whose proof frames are the sender's
    own proof followed by `proofs`, then the sender's default-code
    `VERIFY` frame and a body frame calling `target`.
    """
    return Transaction(
        sender=sender,
        frames=[
            Frame.proof(sender),
            *proofs,
            Frame.verify(),
            body(target),
        ],
        **kwargs,
    )


def accepting_verifier(pre: Alloc, code: Bytecode | None = None) -> Address:
    """Deploy a contract verifier, accepting every claim by default."""
    return pre.deploy_contract(code=Op.STOP if code is None else code)


def contract_proof(
    verifier: Address,
    proof: bytes = b"",
    msg: bytes | None = DIGEST,
    gas_limit: int = 100_000,
    **overrides: object,
) -> Frame:
    """Return a proof frame claiming `(verifier, key 1, msg)`."""
    return Frame.proof(
        key=Hash(1),
        msg=msg,
        proof=proof,
        target=verifier,
        gas_limit=gas_limit,
        **overrides,  # type: ignore[arg-type]
    )


def leansphincs_proof(**overrides: object) -> Frame:
    """Return a proof frame proving the leanSPHINCS vector's claim."""
    fields: Dict[str, object] = dict(
        key=LEANSPHINCS_PUBLIC_KEY,
        msg=DIGEST,
        proof=LEANSPHINCS_SIGNATURE,
        target=Spec.LEANSPHINCS_VERIFIER,
    )
    fields.update(overrides)
    return Frame.proof(**fields)  # type: ignore[arg-type]


def expect_outcome(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    sender: EOA,
    target: Address,
    tx: Transaction,
    valid: bool,
    env: Environment | None = None,
) -> None:
    """
    Fill `tx`: when valid, its body runs and the sender pays for the
    settled gas; when invalid, nothing happens.
    """
    if valid:
        tx = tx.resolve_frames(fork)
        post = {
            sender: Account(
                nonce=1,
                balance_change=-GasFee(
                    tx, gas=tx.frame_settlement(fork).payer_gas_used()
                ),
            ),
            target: Account(storage={SLOT_EXECUTED: 1}),
        }
    else:
        tx = tx.resolve_frames(fork)
        post = {
            sender: Account(nonce=0, balance_change=0),
            target: Account(storage={}),
        }
    state_test(pre=pre, tx=tx, post=post, env=env or Environment())


# --- Static constraints ----------------------------------------------------


STATIC_CONSTRAINT_CASES = [
    pytest.param("valid", id="valid"),
    pytest.param(
        "after_verify_frame",
        id="after_verify_frame",
        marks=pytest.mark.exception_test,
    ),
    pytest.param(
        "after_sender_frame",
        id="after_sender_frame",
        marks=pytest.mark.exception_test,
    ),
    pytest.param(
        "between_proofs_and_default",
        id="behind_a_default",
        marks=pytest.mark.exception_test,
    ),
    pytest.param(
        "approve_payment_flag",
        id="approve_payment_flag",
        marks=pytest.mark.exception_test,
    ),
    pytest.param(
        "approve_execution_flag",
        id="approve_execution_flag",
        marks=pytest.mark.exception_test,
    ),
    pytest.param(
        "atomic_batch_flag",
        id="atomic_batch_flag",
        marks=pytest.mark.exception_test,
    ),
    pytest.param(
        "state_gas", id="state_gas", marks=pytest.mark.exception_test
    ),
    pytest.param("value", id="value", marks=pytest.mark.exception_test),
    pytest.param(
        "empty_data", id="empty_data", marks=pytest.mark.exception_test
    ),
    pytest.param(
        "data_63_bytes",
        id="data_63_bytes",
        marks=pytest.mark.exception_test,
    ),
    pytest.param("data_64_bytes", id="data_64_bytes"),
    pytest.param("zero_key", id="zero_key", marks=pytest.mark.exception_test),
    pytest.param(
        "commit_over_sig_hash",
        id="commit_over_sig_hash",
        marks=pytest.mark.exception_test,
    ),
    pytest.param("commit_explicit_msg", id="commit_explicit_msg"),
    pytest.param("read_over_sig_hash", id="read_over_sig_hash"),
    pytest.param("commit_and_read", id="commit_and_read"),
    pytest.param(
        "commit_flag_on_verify",
        id="commit_flag_on_verify",
        marks=pytest.mark.exception_test,
    ),
    pytest.param(
        "read_flag_on_verify",
        id="read_flag_on_verify",
        marks=pytest.mark.exception_test,
    ),
    pytest.param(
        "read_flag_on_sender",
        id="read_flag_on_sender",
        marks=pytest.mark.exception_test,
    ),
    pytest.param(
        "commit_flag_on_default",
        id="commit_flag_on_default",
        marks=pytest.mark.exception_test,
    ),
]
"""
Cases of the static constraints on proof frames and on the proof flags of
other frames, each invalid one marked as an exception test.
"""


def static_constraint_tx(
    pre: Alloc, case: str
) -> Tuple[EOA, Address, Transaction]:
    """
    Return the sender, the body frame's target and the transaction of a
    static constraint case.
    """
    sender = pre.fund_eoa()
    target = body_target(pre)
    verifier = accepting_verifier(pre)
    proof: Frame = contract_proof(verifier)
    error: TransactionException | None = INVALID_FORMAT
    verify = Frame.verify()
    body_frame = body(target)
    frames: List[Frame]

    match case:
        case "valid":
            error = None
        case "after_verify_frame":
            frames = [Frame.proof(sender), verify, proof, body_frame]
        case "after_sender_frame":
            frames = [Frame.proof(sender), verify, body_frame, proof]
        case "between_proofs_and_default":
            frames = [
                Frame.proof(sender),
                Frame.default(target=target),
                proof,
                verify,
                body_frame,
            ]
        case "approve_payment_flag":
            proof.flags = HexNumber(FrameFlag.APPROVE_PAYMENT)
        case "approve_execution_flag":
            proof.flags = HexNumber(FrameFlag.APPROVE_EXECUTION)
        case "atomic_batch_flag":
            proof.flags = HexNumber(FrameFlag.ATOMIC_BATCH)
        case "state_gas":
            proof.state_gas_limit = HexNumber(1)
        case "value":
            proof.value = HexNumber(1)
        case "empty_data":
            proof.data = Bytes(b"")
        case "data_63_bytes":
            proof.data = Bytes(proof.data[:63])
        case "data_64_bytes":
            # The proof is empty; the claim still reaches the verifier.
            error = None
        case "zero_key":
            proof = contract_proof(verifier)
            proof.data = Bytes(bytes(32) + proof.data[32:])
        case "commit_over_sig_hash":
            proof = contract_proof(verifier, msg=None, commit=True)
        case "commit_explicit_msg":
            proof = contract_proof(verifier, proof=b"\x01", commit=True)
            error = None
        case "read_over_sig_hash":
            proof = contract_proof(verifier, msg=None, read=True)
            error = None
        case "commit_and_read":
            proof = contract_proof(verifier, commit=True, read=True)
            error = None
        case "commit_flag_on_verify":
            verify = Frame.verify(
                flags=Spec.APPROVE_EXECUTION_AND_PAYMENT
                | Spec.PROOF_COMMIT_FLAG
            )
        case "read_flag_on_verify":
            verify = Frame.verify(
                flags=Spec.APPROVE_EXECUTION_AND_PAYMENT | Spec.PROOF_READ_FLAG
            )
        case "read_flag_on_sender":
            body_frame = Frame.sender(
                target=target, flags=Spec.PROOF_READ_FLAG
            )
        case "commit_flag_on_default":
            body_frame = Frame.default(
                target=target, flags=Spec.PROOF_COMMIT_FLAG
            )
        case _:
            raise ValueError(case)

    if case not in (
        "after_verify_frame",
        "after_sender_frame",
        "between_proofs_and_default",
    ):
        frames = [Frame.proof(sender), proof, verify, body_frame]

    tx = Transaction(sender=sender, frames=frames, error=error)
    return sender, target, tx


@pytest.mark.parametrize("case", STATIC_CONSTRAINT_CASES)
def test_proof_frame_static_constraints(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    case: str,
) -> None:
    """
    Check each static constraint on proof frames, and on the proof flags
    of other frames, with a valid counterpart where one exists.
    """
    sender, target, tx = static_constraint_tx(pre, case)
    if tx.error is None:
        expect_outcome(state_test, pre, fork, sender, target, tx, True)
        return
    tx = tx.resolve_frames(fork)
    state_test(
        pre=pre,
        tx=tx,
        post={
            sender: Account(nonce=0, balance_change=0),
            target: Account(storage={}),
        },
    )


@pytest.mark.parametrize("case", STATIC_CONSTRAINT_CASES)
def test_proof_frame_static_constraints_transaction(
    transaction_test: TransactionTestFiller,
    pre: Alloc,
    fork: Fork,
    case: str,
) -> None:
    """
    Assert the static constraints of `test_proof_frame_static_constraints`
    on the transaction itself rather than on a block containing it.
    """
    _, _, tx = static_constraint_tx(pre, case)
    transaction_test(pre=pre, tx=tx.resolve_frames(fork))


@pytest.mark.parametrize("proof_count", [2, 4])
def test_leading_proof_frames(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    proof_count: int,
) -> None:
    """
    Lead the frame list with several proof frames, each charged its full
    budget in its receipt, before the default-code `VERIFY` frame.
    """
    sender = pre.fund_eoa()
    target = body_target(pre)
    verifier = accepting_verifier(pre)
    proofs = [
        contract_proof(verifier, proof=bytes([i]))
        for i in range(proof_count - 1)
    ]
    tx = proving_tx(sender, target, proofs)
    expect_outcome(state_test, pre, fork, sender, target, tx, True)


# --- Verifier precompiles --------------------------------------------------


def secp256k1_invalid_proof(signer: EOA, variant: str) -> Frame:
    """Return a secp256k1 proof of `DIGEST` varied as `variant` says."""
    frame = Frame.proof(signer, msg=DIGEST)
    proof = bytes(frame.proof_bytes)
    claim = bytes(frame.proof_claim)
    match variant:
        case "v_2":
            proof = tampered_secp256k1(proof, v=2)
        case "v_27":
            proof = tampered_secp256k1(proof, v=27)
        case "r_zero":
            proof = tampered_secp256k1(proof, r=0)
        case "r_order":
            proof = tampered_secp256k1(proof, r=SECP256K1N)
        case "r_not_on_curve":
            proof = tampered_secp256k1(proof, r=SECP256K1_NON_RESIDUE_R)
        case "s_zero":
            proof = tampered_secp256k1(proof, s=0)
        case "s_half_order":
            key, proof = secp256k1_half_order_proof()
            claim = bytes(key) + claim[32:]
        case "s_above_half_order":
            proof = tampered_secp256k1(proof, s=SECP256K1N // 2 + 1)
        case "high_s":
            proof = high_s_complement(proof)
        case "flipped_v":
            proof = tampered_secp256k1(proof, v=proof[0] ^ 1)
        case "short":
            proof = proof[:64]
        case "long":
            proof = proof + b"\x00"
        case "other_key":
            claim = bytes(Address(0x1234)).rjust(32, b"\x00") + claim[32:]
        case "unpadded_key_high_bytes":
            claim = b"\x01" + claim[1:]
        case "other_msg":
            claim = claim[:32] + bytes(Hash(2))
        case _:
            raise ValueError(variant)
    frame.data = Bytes(claim + proof)
    return frame


P256_KEY_VARIANTS = (
    "s_half_order",
    "off_curve",
    "qx_field_prime",
    "qy_field_prime",
    "infinity",
)
"""P-256 variants replacing the public key, whose claims name the new key."""

VALID_VARIANTS = ("valid", "s_half_order")
"""Variants of `test_verifier_precompile_claims` whose proof holds."""


def p256_invalid_proof(variant: str) -> Frame:
    """
    Return a P-256 proof of `DIGEST` varied as `variant` says. A variant
    replacing the public key names the replacement in its claim, so the
    key's own checks are reached.
    """
    frame = Frame.proof(P256_SIGNER, msg=DIGEST)
    claim = bytes(frame.proof_claim)
    proof: bytes = P256_SIGNATURE
    match variant:
        case "r_zero":
            proof = p256_digest_proof(r=0)
        case "r_order":
            proof = p256_digest_proof(r=SECP256R1N)
        case "s_zero":
            proof = p256_digest_proof(s=0)
        case "s_half_order":
            proof = p256_half_order_proof()
        case "s_above_half_order":
            proof = p256_digest_proof(s=SECP256R1N // 2 + 1)
        case "high_s":
            proof = p256_digest_proof(s=SECP256R1N - P256_S)
        case "off_curve":
            proof = p256_digest_proof(qy=P256_QY ^ 1)
        case "qx_field_prime":
            proof = p256_digest_proof(qx=SECP256R1P)
        case "qy_field_prime":
            proof = p256_digest_proof(qy=SECP256R1P)
        case "infinity":
            proof = p256_digest_proof(qx=0, qy=0)
        case "short":
            proof = proof[:127]
        case "long":
            proof = proof + b"\x00"
        case "other_key":
            claim = bytes(Address(0x1234)).rjust(32, b"\x00") + claim[32:]
        case "unpadded_key_high_bytes":
            claim = b"\x01" + claim[1:]
        case "other_msg":
            claim = claim[:32] + bytes(Hash(2))
        case _:
            raise ValueError(variant)
    if variant in P256_KEY_VARIANTS:
        claim = bytes(p256_key(proof)) + claim[32:]
    frame.data = Bytes(claim + proof)
    return frame


def leansphincs_invalid_proof(variant: str) -> Frame:
    """Return a leanSPHINCS proof of `DIGEST` broken as `variant` says."""
    signature = bytes(LEANSPHINCS_SIGNATURE)
    key = bytes(LEANSPHINCS_PUBLIC_KEY)
    msg = bytes(DIGEST)
    match variant:
        case "flipped_randomizer":
            signature = bytes([signature[0] ^ 1]) + signature[1:]
        case "flipped_last_byte":
            signature = signature[:-1] + bytes([signature[-1] ^ 1])
        case "short":
            signature = signature[:-1]
        case "long":
            signature = signature + b"\x00"
        case "other_key":
            key = key[:16] + bytes(16)
        case "other_msg":
            msg = bytes(Hash(2))
        case _:
            raise ValueError(variant)
    return leansphincs_proof(key=key, msg=msg, proof=signature)


@pytest.mark.parametrize(
    "verifier,variant",
    [
        *[
            pytest.param("secp256k1", v, id=f"secp256k1-{v}")
            for v in VALID_VARIANTS
        ],
        *[
            pytest.param(
                "secp256k1",
                v,
                id=f"secp256k1-{v}",
                marks=pytest.mark.exception_test,
            )
            for v in (
                "v_2",
                "v_27",
                "r_zero",
                "r_order",
                "r_not_on_curve",
                "s_zero",
                "s_above_half_order",
                "high_s",
                "flipped_v",
                "short",
                "long",
                "other_key",
                "unpadded_key_high_bytes",
                "other_msg",
            )
        ],
        *[pytest.param("p256", v, id=f"p256-{v}") for v in VALID_VARIANTS],
        *[
            pytest.param(
                "p256", v, id=f"p256-{v}", marks=pytest.mark.exception_test
            )
            for v in (
                "r_zero",
                "r_order",
                "s_zero",
                "s_above_half_order",
                "high_s",
                "off_curve",
                "qx_field_prime",
                "qy_field_prime",
                "infinity",
                "short",
                "long",
                "other_key",
                "unpadded_key_high_bytes",
                "other_msg",
            )
        ],
        pytest.param("leansphincs", "valid", id="leansphincs-valid"),
        *[
            pytest.param(
                "leansphincs",
                v,
                id=f"leansphincs-{v}",
                marks=pytest.mark.exception_test,
            )
            for v in (
                "flipped_randomizer",
                "flipped_last_byte",
                "short",
                "long",
                "other_key",
                "other_msg",
            )
        ],
    ],
)
def test_verifier_precompile_claims(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    verifier: str,
    variant: str,
) -> None:
    """
    Prove an explicit-digest claim with each verifier precompile: a valid
    proof holds, and every malformed or invalid one invalidates the
    transaction.
    """
    sender = pre.fund_eoa()
    target = body_target(pre)
    signer = pre.fund_eoa(amount=0)
    match verifier, variant:
        case "secp256k1", "valid":
            proof = Frame.proof(signer, msg=DIGEST)
        case "secp256k1", _:
            proof = secp256k1_invalid_proof(signer, variant)
        case "p256", "valid":
            proof = Frame.proof(P256_SIGNER, msg=DIGEST)
        case "p256", _:
            proof = p256_invalid_proof(variant)
        case "leansphincs", "valid":
            proof = leansphincs_proof()
        case "leansphincs", _:
            proof = leansphincs_invalid_proof(variant)
        case _:
            raise ValueError(verifier)
    valid = variant in VALID_VARIANTS
    tx = proving_tx(
        sender,
        target,
        [proof],
        error=None if valid else INVALID_EXECUTION,
    )
    expect_outcome(state_test, pre, fork, sender, target, tx, valid)


@pytest.mark.parametrize(
    "verifier",
    [
        pytest.param(Spec.SECP256K1_VERIFIER, id="secp256k1"),
        pytest.param(Spec.P256_VERIFIER, id="p256"),
        pytest.param(Spec.LEANSPHINCS_VERIFIER, id="leansphincs"),
    ],
)
@pytest.mark.parametrize(
    "gas_delta",
    [
        pytest.param(-1, id="one_short", marks=pytest.mark.exception_test),
        pytest.param(0, id="exact"),
        pytest.param(10_000, id="surplus"),
    ],
)
def test_verifier_precompile_gas(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    verifier: Address,
    gas_delta: int,
) -> None:
    """
    Budget a verifier precompile's proof frame around its warm access
    plus the precompile's cost: one gas short fails the claim, and any
    budget that suffices is charged in full.
    """
    sender = pre.fund_eoa()
    target = body_target(pre)
    gas_limit = PRECOMPILE_ENTRY_GAS + VERIFIER_GAS[verifier] + gas_delta
    if verifier == Spec.SECP256K1_VERIFIER:
        proof = Frame.proof(
            pre.fund_eoa(amount=0), msg=DIGEST, gas_limit=gas_limit
        )
    elif verifier == Spec.P256_VERIFIER:
        proof = Frame.proof(P256_SIGNER, msg=DIGEST, gas_limit=gas_limit)
    else:
        proof = leansphincs_proof(gas_limit=gas_limit)
    valid = gas_delta >= 0
    tx = proving_tx(
        sender,
        target,
        [proof],
        error=None if valid else INVALID_EXECUTION,
    )
    expect_outcome(state_test, pre, fork, sender, target, tx, valid)


@pytest.mark.parametrize(
    "msg_zero,signs_sig_hash",
    [
        pytest.param(True, True, id="sig_hash"),
        pytest.param(False, False, id="msg"),
        pytest.param(
            True,
            False,
            id="zero_msg_proof_over_zero_digest",
            marks=pytest.mark.exception_test,
        ),
        pytest.param(
            False,
            True,
            id="msg_proof_over_sig_hash",
            marks=pytest.mark.exception_test,
        ),
    ],
)
def test_secp256k1_proof_of_another_account(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    msg_zero: bool,
    signs_sig_hash: bool,
) -> None:
    """
    Prove a claim by an account other than the sender, over the
    canonical signature hash or an explicit digest: the verifier checks
    the key, not the sender. A proof signing the other digest than the
    claim names fails: a zero `msg` never stands for the zero digest.
    """
    sender = pre.fund_eoa()
    target = body_target(pre)
    other = pre.fund_eoa(amount=0)
    match msg_zero, signs_sig_hash:
        case True, False:
            proof = Frame.proof(other, proof=other.sign_message(Hash(0)))
        case False, True:
            proof = Frame.proof(other, msg=DIGEST)
            # Signing the transaction fills in a signature of the
            # canonical signature hash, while the claim names `DIGEST`.
            proof.signed_by = other
        case _:
            proof = Frame.proof(other, msg=None if msg_zero else DIGEST)
    valid = msg_zero == signs_sig_hash
    tx = proving_tx(
        sender,
        target,
        [proof],
        error=None if valid else INVALID_EXECUTION,
    )
    expect_outcome(state_test, pre, fork, sender, target, tx, valid)


# --- Contract verifiers ----------------------------------------------------


@pytest.mark.parametrize(
    "gas_delta",
    [
        pytest.param(-1, id="one_short", marks=pytest.mark.exception_test),
        pytest.param(0, id="exact"),
    ],
)
@pytest.mark.parametrize(
    "warm_elsewhere",
    [
        pytest.param(False, id="cold"),
        pytest.param(True, id="coinbase"),
    ],
)
def test_contract_verifier_charged_cold(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    gas_delta: int,
    warm_elsewhere: bool,
) -> None:
    """
    Charge a contract verifier's entry access as cold against the proof
    frame's own access sets, even when it is the block's coinbase, which
    every other frame finds warm.
    """
    sender = pre.fund_eoa()
    target = body_target(pre)
    verifier = accepting_verifier(pre)
    proof = contract_proof(
        verifier, gas_limit=fork.gas_costs().COLD_ACCOUNT_ACCESS + gas_delta
    )
    valid = gas_delta >= 0
    tx = proving_tx(
        sender,
        target,
        [proof],
        error=None if valid else INVALID_EXECUTION,
    )
    env = Environment(fee_recipient=verifier) if warm_elsewhere else None
    tx = tx.resolve_frames(fork)
    if valid:
        post = {
            sender: Account(nonce=1),
            target: Account(storage={SLOT_EXECUTED: 1}),
        }
    else:
        post = {sender: Account(nonce=0), target: Account(storage={})}
    state_test(pre=pre, tx=tx, post=post, env=env or Environment())


@pytest.mark.exception_test
def test_proof_frame_warms_nothing_for_later_proofs(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
) -> None:
    """
    Charge a second proof frame calling the same contract verifier as
    cold again: the first proof frame's access sets are discarded.
    """
    sender = pre.fund_eoa()
    target = body_target(pre)
    verifier = accepting_verifier(pre)
    tx = proving_tx(
        sender,
        target,
        [
            contract_proof(
                verifier, gas_limit=fork.gas_costs().COLD_ACCOUNT_ACCESS
            ),
            contract_proof(
                verifier, gas_limit=fork.gas_costs().COLD_ACCOUNT_ACCESS - 1
            ),
        ],
        error=INVALID_EXECUTION,
    )
    expect_outcome(state_test, pre, fork, sender, target, tx, False)


def test_proof_frame_warms_nothing_for_later_frames(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
) -> None:
    """
    Measure a body frame's access to a contract verifier as cold after a
    proof frame called it.
    """
    sender = pre.fund_eoa()
    verifier = accepting_verifier(pre)
    probe_code = (
        Op.GAS
        + Op.POP(Op.EXTCODESIZE(verifier))
        + Op.GAS
        + Op.SWAP1
        + Op.SUB
        + Op.PUSH0
        + Op.SSTORE
        + Op.STOP
    )
    probe = pre.deploy_contract(code=probe_code)
    tx = Transaction(
        sender=sender,
        frames=[
            Frame.proof(sender),
            contract_proof(verifier),
            Frame.verify(),
            Frame.sender(target=probe),
        ],
    )
    # EXTCODESIZE's cold access, plus the PUSH20 and the second GAS.
    measured = (Op.POP(Op.EXTCODESIZE(verifier)) + Op.GAS).execution_cost(fork)
    state_test(
        pre=pre,
        tx=tx,
        post={probe: Account(storage={0: measured})},
    )


@pytest.mark.parametrize(
    "gas_delta",
    [
        pytest.param(-1, id="one_short", marks=pytest.mark.exception_test),
        pytest.param(0, id="exact"),
    ],
)
def test_sender_as_verifier(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    gas_delta: int,
) -> None:
    """
    Resolve a proof frame with an empty target to the sender, whose code
    is then the verifier: it runs in the pure context, its entry access
    is charged as cold although the sender is warm in every other frame,
    and `PROOFPARAM` reports the sender as the claim's verifier.
    """
    verifier_path = (
        Op.JUMPI(Op.ADD(Op.PC, 0), Op.CALLDATASIZE) + Op.JUMPDEST + Op.STOP
    )
    code = Conditional(
        condition=Op.CALLDATASIZE,
        if_true=Op.STOP,
        if_false=Conditional(
            condition=Op.EQ(
                Op.PROOFPARAM(0, Spec.PROOFPARAM_VERIFIER), Op.ADDRESS
            ),
            if_true=APPROVE_ALL,
            if_false=Op.REVERT(0, 0),
        ),
    )
    sender = pre.deploy_contract(code=code, balance=10**18)
    target = body_target(pre)
    valid = gas_delta >= 0
    tx = Transaction(
        sender=sender,
        nonce=1,
        frames=[
            Frame.proof(
                key=Hash(1),
                msg=DIGEST,
                proof=b"",
                code=verifier_path,
                gas_limit_delta=gas_delta,
            ),
            Frame.verify(pin_gas=False),
            body(target),
        ],
        error=None if valid else INVALID_EXECUTION,
    ).resolve_frames(fork, pin_total_gas=False)
    assert tx.frames is not None
    assert int(tx.frames[0].gas_limit) == (
        fork.gas_costs().COLD_ACCOUNT_ACCESS
        + verifier_path.execution_cost(fork)
        + gas_delta
    )
    state_test(
        pre=pre,
        tx=tx,
        post={
            sender: Account(nonce=2 if valid else 1),
            target: Account(storage={SLOT_EXECUTED: 1} if valid else {}),
        },
    )


@pytest.mark.parametrize(
    "verifier_kind",
    [
        pytest.param("empty_account", id="empty_account"),
        pytest.param("nonexistent", id="nonexistent"),
        pytest.param("sender_default", id="sender_resolved"),
        pytest.param("delegated", id="delegated_to_accepting"),
        pytest.param("delegated_to_precompile", id="delegated_to_verifier"),
    ],
)
@pytest.mark.exception_test
def test_contract_verifier_without_code(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    verifier_kind: str,
) -> None:
    """
    Fail the claim of a proof frame whose verifier has no code — the
    default code reverts for a proof frame — or carries an EIP-7702
    delegation indicator, which halts since that code can change.
    """
    sender = pre.fund_eoa()
    target = body_target(pre)
    proof: Frame
    match verifier_kind:
        case "empty_account":
            proof = contract_proof(pre.fund_eoa(amount=1))
        case "nonexistent":
            proof = contract_proof(Address(0xDEAD0001))
        case "sender_default":
            # An empty target resolves to the sender, an EOA.
            proof = contract_proof(sender)
            proof.target = None
        case "delegated":
            proof = contract_proof(
                pre.fund_eoa(delegation=accepting_verifier(pre))
            )
        case "delegated_to_precompile":
            proof = Frame.proof(
                pre.fund_eoa(amount=0), msg=DIGEST, gas_limit=100_000
            )
            proof.target = pre.fund_eoa(delegation=Spec.SECP256K1_VERIFIER)
        case _:
            raise ValueError(verifier_kind)
    tx = proving_tx(sender, target, [proof], error=INVALID_EXECUTION)
    expect_outcome(state_test, pre, fork, sender, target, tx, False)


@pytest.mark.parametrize(
    "msg_zero",
    [pytest.param(True, id="sig_hash"), pytest.param(False, id="digest")],
)
def test_contract_verifier_calldata(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    msg_zero: bool,
) -> None:
    """
    Call a contract verifier with `key || msg || proof`, the canonical
    signature hash standing in for a zero `msg`, with no value, as the
    entry point.
    """
    sender = pre.fund_eoa()
    target = body_target(pre)
    proof_bytes = b"\xab" * 40
    checks = Op.EQ(Op.CALLDATASIZE, 64 + len(proof_bytes))
    code = (
        Op.JUMPI(0x80, Op.ISZERO(checks))
        + Op.JUMPI(0x80, Op.ISZERO(Op.EQ(Op.CALLDATALOAD(0), 1)))
        + Op.JUMPI(0x80, Op.CALLVALUE)
        + (
            Op.JUMPI(0x80, Op.ISZERO(Op.CALLDATALOAD(32)))
            if msg_zero
            else Op.JUMPI(
                0x80, Op.ISZERO(Op.EQ(Op.CALLDATALOAD(32), Hash(DIGEST)))
            )
        )
        + Op.JUMPI(
            0x80,
            Op.ISZERO(
                Op.EQ(
                    Op.CALLDATALOAD(64),
                    int.from_bytes(proof_bytes[:32], "big"),
                )
            ),
        )
        + Op.STOP
    )
    assert len(code) <= 0x80
    code = code + Op.JUMPDEST * (0x80 - len(code) + 1) + Op.REVERT(0, 0)
    verifier = accepting_verifier(pre, code)
    proof = contract_proof(
        verifier, proof=proof_bytes, msg=None if msg_zero else DIGEST
    )
    tx = proving_tx(sender, target, [proof])
    expect_outcome(state_test, pre, fork, sender, target, tx, True)


@pytest.mark.parametrize(
    "ending",
    [
        pytest.param(Op.STOP, id="stop"),
        pytest.param(Op.RETURN(0, 0), id="return_nothing"),
        pytest.param(Op.MSTORE(0, 0) + Op.RETURN(0, 32), id="return_zero"),
        pytest.param(
            Op.REVERT(0, 0), id="revert", marks=pytest.mark.exception_test
        ),
        pytest.param(
            Op.INVALID, id="invalid", marks=pytest.mark.exception_test
        ),
    ],
)
def test_contract_verifier_outcome(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    ending: Bytecode,
) -> None:
    """
    Hold a claim if and only if its verifier call succeeds, whatever it
    returns.
    """
    sender = pre.fund_eoa()
    target = body_target(pre)
    verifier = accepting_verifier(pre, ending)
    valid = ending not in (Op.REVERT(0, 0), Op.INVALID)
    tx = proving_tx(
        sender,
        target,
        [contract_proof(verifier)],
        error=None if valid else INVALID_EXECUTION,
    )
    expect_outcome(state_test, pre, fork, sender, target, tx, valid)


# --- The pure context ------------------------------------------------------

PURE_CONTEXT_HALTING_OPS = [
    Op.ADDRESS,
    Op.BALANCE,
    Op.ORIGIN,
    Op.CALLER,
    Op.GASPRICE,
    Op.EXTCODESIZE,
    Op.EXTCODECOPY,
    Op.EXTCODEHASH,
    Op.BLOCKHASH,
    Op.COINBASE,
    Op.TIMESTAMP,
    Op.NUMBER,
    Op.PREVRANDAO,
    Op.GASLIMIT,
    Op.CHAINID,
    Op.SELFBALANCE,
    Op.BASEFEE,
    Op.BLOBHASH,
    Op.BLOBBASEFEE,
    Op.SLOTNUM,
    Op.SLOAD,
    Op.TLOAD,
    Op.APPROVE,
    Op.TXPARAM,
    Op.FRAMEDATALOAD,
    Op.FRAMEDATACOPY,
    Op.FRAMEPARAM,
    Op.PROOFPARAM,
    Op.CALL,
    Op.CALLCODE,
    Op.DELEGATECALL,
]
"""Instructions that read beyond the verifier's input, or call code."""

STATIC_CONTEXT_HALTING_OPS = [
    Op.SSTORE,
    Op.TSTORE,
    Op.LOG0,
    Op.LOG1,
    Op.LOG2,
    Op.LOG3,
    Op.LOG4,
    Op.CREATE,
    Op.CREATE2,
    Op.SELFDESTRUCT,
]
"""State writes, which halt as in any static call."""


def run_opcode(op: Opcode) -> Bytecode:
    """Return code running `op` on zero operands, then stopping."""
    code = Bytecode()
    for _ in range(max(op.popped_stack_items, op.min_stack_height)):
        code += Op.PUSH0
    code += op
    for _ in range(op.pushed_stack_items):
        code += Op.POP
    return code + Op.STOP


PURE_CONTEXT_ADMITTED_OP_CODE: Dict[Opcode, Bytecode] = {
    Op.JUMP: Op.JUMP(3) + Op.JUMPDEST + Op.STOP,
    Op.JUMPI: Op.JUMPI(5, 1) + Op.JUMPDEST + Op.STOP,
    Op.DUPN: run_opcode(Op.DUPN[17]),
    Op.SWAPN: run_opcode(Op.SWAPN[17]),
    Op.EXCHANGE: run_opcode(Op.EXCHANGE[1, 2]),
}
"""Code running an admitted instruction that needs more than `run_opcode`."""

PURE_CONTEXT_ADMITTED_ELSEWHERE = {Op.STATICCALL, Op.REVERT}
"""
Admitted instructions whose outcome depends on more than admission:
`STATICCALL` on its callee (`test_pure_context_staticcall`), and
`REVERT`, which fails the claim of itself
(`test_contract_verifier_outcome`).
"""


def pure_context_verifier_code(op: Opcode) -> Bytecode:
    """Return a contract verifier's code running `op`."""
    if op in PURE_CONTEXT_ADMITTED_OP_CODE:
        return PURE_CONTEXT_ADMITTED_OP_CODE[op]
    if op.data_portion_length > 0:
        op = op[0]
    return run_opcode(op)


def pure_context_opcode_cases(fork: Fork) -> Iterator[ParameterSet]:
    """
    Yield each instruction the pure context bans, which halts, and every
    other instruction valid on `fork`, which it admits.
    """
    valid_opcodes = fork.valid_opcodes()
    halting = PURE_CONTEXT_HALTING_OPS + STATIC_CONTEXT_HALTING_OPS
    for op in halting:
        assert op in valid_opcodes, f"{op} is not valid on {fork}"
        yield pytest.param(
            op, False, id=f"halts-{op}", marks=pytest.mark.exception_test
        )
    for op in valid_opcodes:
        if op in halting or op in PURE_CONTEXT_ADMITTED_ELSEWHERE:
            continue
        yield pytest.param(op, True, id=f"allowed-{op}")


@pytest.mark.parametrize_by_fork("op,valid", pure_context_opcode_cases)
def test_pure_context_opcodes(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    op: Opcode,
    valid: bool,
) -> None:
    """
    Run each instruction the pure context bans in a contract verifier,
    which fails the claim, and every other valid instruction, which it
    admits.
    """
    sender = pre.fund_eoa()
    target = body_target(pre)
    verifier = accepting_verifier(pre, pure_context_verifier_code(op))
    tx = proving_tx(
        sender,
        target,
        [contract_proof(verifier)],
        error=None if valid else INVALID_EXECUTION,
    )
    expect_outcome(state_test, pre, fork, sender, target, tx, valid)


@pytest.mark.parametrize(
    "callee,valid",
    [
        pytest.param("identity", True, id="identity_precompile"),
        pytest.param("ecrecover", True, id="ecrecover_precompile"),
        pytest.param("p256verify", True, id="p256verify_precompile"),
        pytest.param("secp256k1_verifier", True, id="verifier_precompile"),
        pytest.param(
            "contract", False, id="contract", marks=pytest.mark.exception_test
        ),
        *[
            pytest.param(
                callee, False, id=callee, marks=pytest.mark.exception_test
            )
            for callee in (
                "empty_account",
                "inactive_0x81a0",
                "inactive_0x81a4",
                "inactive_0x12",
                "delegated_to_precompile",
            )
        ],
    ],
)
def test_pure_context_staticcall(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    callee: str,
    valid: bool,
) -> None:
    """
    Admit a `STATICCALL` from a contract verifier only to an active
    precompile; any other callee halts, failing the claim, including an
    unassigned address in the precompile range and an account delegated
    to a precompile. A precompile call's own failure does not, since the
    verifier carries on.
    """
    sender = pre.fund_eoa()
    target = body_target(pre)
    match callee:
        case "identity":
            address = Address(0x04)
        case "ecrecover":
            address = Address(0x01)
        case "p256verify":
            address = Address(0x100)
        case "secp256k1_verifier":
            address = Spec.SECP256K1_VERIFIER
        case "contract":
            address = pre.deploy_contract(code=Op.STOP)
        case "empty_account":
            address = Address(0xDEAD0002)
        case "inactive_0x81a0":
            address = Address(0x81A0)
        case "inactive_0x81a4":
            address = Address(0x81A4)
        case "inactive_0x12":
            address = Address(0x12)
        case "delegated_to_precompile":
            address = pre.fund_eoa(amount=0, delegation=Address(0x04))
        case _:
            raise ValueError(callee)
    code = Op.POP(Op.STATICCALL(gas=50_000, address=address)) + Op.STOP
    verifier = accepting_verifier(pre, code)
    tx = proving_tx(
        sender,
        target,
        [contract_proof(verifier)],
        error=None if valid else INVALID_EXECUTION,
    )
    expect_outcome(state_test, pre, fork, sender, target, tx, valid)


@pytest.mark.exception_test
@pytest.mark.parametrize("call_op", [Op.CALL, Op.CALLCODE, Op.DELEGATECALL])
@pytest.mark.parametrize(
    "precompile",
    [
        pytest.param(Address(0x04), id="identity"),
        pytest.param(Spec.SECP256K1_VERIFIER, id="secp256k1_verifier"),
    ],
)
def test_pure_context_call_to_precompile(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    call_op: Op,
    precompile: Address,
) -> None:
    """
    Halt a contract verifier's `CALL`, `CALLCODE` or `DELEGATECALL` even
    to an active precompile, failing the claim: only `STATICCALL` reaches
    one.
    """
    sender = pre.fund_eoa()
    target = body_target(pre)
    code = Op.POP(call_op(gas=50_000, address=precompile)) + Op.STOP
    verifier = accepting_verifier(pre, code)
    tx = proving_tx(
        sender,
        target,
        [contract_proof(verifier)],
        error=INVALID_EXECUTION,
    )
    expect_outcome(state_test, pre, fork, sender, target, tx, False)


@pytest.mark.parametrize("verifier", ["secp256k1", "p256", "leansphincs"])
@pytest.mark.parametrize(
    "valid",
    [
        pytest.param(True, id="valid"),
        pytest.param(False, id="broken", marks=pytest.mark.exception_test),
    ],
)
def test_pure_context_precompile_result(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    verifier: str,
    valid: bool,
) -> None:
    """
    Let a contract verifier check a signature through each verifier
    precompile: the precompile's word 1 tells its success apart from a
    call to an address without code, and a broken proof fails the claim
    through the contract's own `REVERT`.
    """
    sender = pre.fund_eoa()
    target = body_target(pre)
    match verifier, valid:
        case "secp256k1", True:
            inner = Frame.proof(pre.fund_eoa(amount=0), msg=DIGEST)
        case "secp256k1", False:
            inner = secp256k1_invalid_proof(
                pre.fund_eoa(amount=0), "other_msg"
            )
        case "p256", True:
            inner = Frame.proof(P256_SIGNER, msg=DIGEST)
        case "p256", False:
            inner = p256_invalid_proof("other_msg")
        case "leansphincs", True:
            inner = leansphincs_proof()
        case "leansphincs", False:
            inner = leansphincs_invalid_proof("other_msg")
        case _:
            raise ValueError(verifier)
    assert inner.target is not None
    # Forward the verifier's own calldata to the verifier precompile and
    # require the word 1 back.
    code = (
        Op.CALLDATACOPY(0, 0, Op.CALLDATASIZE)
        + Op.POP(
            Op.STATICCALL(
                gas=Op.GAS,
                address=inner.target,
                args_offset=0,
                args_size=Op.CALLDATASIZE,
                ret_offset=0,
                ret_size=32,
            )
        )
        + Conditional(
            condition=Op.EQ(Op.MLOAD(0), 1),
            if_true=Op.STOP,
            if_false=Op.REVERT(0, 0),
        )
    )
    proof = contract_proof(accepting_verifier(pre, code))
    proof.data = Bytes(inner.data)
    tx = proving_tx(
        sender,
        target,
        [proof],
        error=None if valid else INVALID_EXECUTION,
    )
    expect_outcome(state_test, pre, fork, sender, target, tx, valid)


# --- The canonical signature hash -----------------------------------------


@pytest.mark.parametrize(
    "commit", [pytest.param(False, id="uncommitted"), True]
)
@pytest.mark.parametrize(
    "proof_bytes",
    [
        pytest.param(b"\x00" * 33, id="zero_proof"),
        pytest.param(b"\xff" * 33, id="nonzero_proof"),
    ],
)
def test_sig_hash_elides_proofs(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    commit: bool,
    proof_bytes: bytes,
) -> None:
    """
    Read the canonical signature hash, which elides each proof to its
    length — and, with `PROOF_COMMIT`, its keccak256 digest — and price
    the proof by its length alone.

    The uncommitted variants share one hash, so a relayer can swap an
    uncommitted proof of the same length without changing it; the
    committed variants do not.
    """
    sender = pre.fund_eoa()
    verifier = accepting_verifier(pre)
    recorder_code = Op.SSTORE(0, Op.TXPARAM(Spec.TXPARAM_SIG_HASH)) + Op.STOP
    recorder = pre.deploy_contract(code=recorder_code)

    def build(proof: bytes) -> Transaction:
        return Transaction(
            sender=sender,
            nonce=0,
            frames=[
                Frame.proof(sender),
                contract_proof(verifier, proof=proof, commit=commit),
                Frame.verify(),
                Frame.sender(target=recorder, code=recorder_code),
            ],
        )

    tx = build(proof_bytes).resolve_frames(fork)
    other = build(bytes(b ^ 0x5A for b in proof_bytes))
    sig_hash = tx.rlp_signing_bytes().keccak256()
    other_sig_hash = other.rlp_signing_bytes().keccak256()
    assert (sig_hash == other_sig_hash) is not commit

    state_test(
        pre=pre,
        tx=tx,
        post={
            recorder: Account(storage={0: sig_hash}),
            sender: Account(
                nonce=1,
                balance_change=-GasFee(
                    tx, gas=tx.frame_settlement(fork).payer_gas_used()
                ),
            ),
        },
    )


@pytest.mark.parametrize(
    "msg_zero",
    [pytest.param(True, id="sig_hash_proof"), pytest.param(False)],
)
def test_sig_hash_covers_proof_claims(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    msg_zero: bool,
) -> None:
    """
    Sign the canonical signature hash with a second secp256k1 proof that
    elides its own proof but commits to its claim and length, and read
    the hash it signs.
    """
    sender = pre.fund_eoa()
    other = pre.fund_eoa(amount=0)
    recorder = pre.deploy_contract(
        code=Op.SSTORE(0, Op.TXPARAM(Spec.TXPARAM_SIG_HASH)) + Op.STOP
    )
    tx = Transaction(
        sender=sender,
        frames=[
            Frame.proof(sender),
            Frame.proof(other, msg=None if msg_zero else DIGEST),
            Frame.verify(),
            Frame.sender(target=recorder, **RECORDER_BUDGET),
        ],
    )
    state_test(
        pre=pre,
        tx=tx,
        post={
            recorder: Account(storage={0: tx.rlp_signing_bytes().keccak256()})
        },
    )


# --- Default code ----------------------------------------------------------


@pytest.mark.parametrize(
    "case,valid",
    [
        pytest.param("index_0", True, id="index_0"),
        pytest.param("index_1", True, id="index_1"),
        pytest.param(
            "empty_data",
            False,
            id="empty_data",
            marks=pytest.mark.exception_test,
        ),
        pytest.param(
            "two_bytes",
            False,
            id="two_bytes",
            marks=pytest.mark.exception_test,
        ),
        pytest.param(
            "index_past_proofs",
            False,
            id="index_past_proofs",
            marks=pytest.mark.exception_test,
        ),
        pytest.param(
            "index_out_of_range",
            False,
            id="index_out_of_range",
            marks=pytest.mark.exception_test,
        ),
        pytest.param(
            "other_key",
            False,
            id="proof_of_another_key",
            marks=pytest.mark.exception_test,
        ),
        pytest.param(
            "explicit_msg",
            False,
            id="proof_of_explicit_msg",
            marks=pytest.mark.exception_test,
        ),
        pytest.param(
            "p256_proof",
            False,
            id="p256_proof",
            marks=pytest.mark.exception_test,
        ),
        pytest.param(
            "ecrecover_verifier",
            False,
            id="ecrecover_verifier",
            marks=pytest.mark.exception_test,
        ),
        pytest.param(
            "contract_verifier",
            False,
            id="contract_verifier",
            marks=pytest.mark.exception_test,
        ),
    ],
)
def test_default_code_proof_index(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    case: str,
    valid: bool,
) -> None:
    """
    Approve through the default code only when the `VERIFY` frame's data
    is one byte naming a proof frame whose verifier is the secp256k1
    verifier, whose key is the frame's resolved target and whose `msg`
    is zero.
    """
    sender = pre.fund_eoa()
    target = body_target(pre)
    other = pre.fund_eoa(amount=0)
    own = Frame.proof(sender)
    first: Frame = Frame.proof(other)
    data: bytes = b"\x00"
    match case:
        case "index_0":
            first = own
            data = b"\x00"
            own = Frame.proof(other)
        case "index_1":
            data = b"\x01"
        case "empty_data":
            data = b""
        case "two_bytes":
            data = b"\x01\x00"
        case "index_past_proofs":
            data = b"\x02"
        case "index_out_of_range":
            data = b"\xff"
        case "other_key":
            data = b"\x00"
        case "explicit_msg":
            first = Frame.proof(sender, msg=DIGEST)
            data = b"\x00"
        case "p256_proof":
            first = Frame.proof(P256_SIGNER)
            data = b"\x00"
        case "ecrecover_verifier":
            first = Frame.proof(sender, target=Address(0x01))
            data = b"\x00"
        case "contract_verifier":
            first = contract_proof(
                accepting_verifier(pre),
                msg=None,
            )
            first.data = Bytes(
                bytes(sender).rjust(32, b"\x00") + first.data[32:]
            )
            data = b"\x00"
        case _:
            raise ValueError(case)
    tx = Transaction(
        sender=sender,
        frames=[
            first,
            own,
            Frame.verify(data=data),
            body(target),
        ],
        error=None if valid else INVALID_EXECUTION,
    )
    expect_outcome(state_test, pre, fork, sender, target, tx, valid)


@pytest.mark.exception_test
def test_default_code_without_proofs(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
) -> None:
    """
    Refuse to approve through the default code when the transaction has
    no proof frame to name.
    """
    sender = pre.fund_eoa()
    target = body_target(pre)
    tx = Transaction(
        sender=sender,
        prove_sender=False,
        frames=[Frame.verify(data=b"\x00"), Frame.sender(target=target)],
        error=INVALID_EXECUTION,
    )
    expect_outcome(state_test, pre, fork, sender, target, tx, False)


# --- Introspection ---------------------------------------------------------


def test_proofparam(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
) -> None:
    """
    Read each proof frame's claim with `PROOFPARAM`, its `msg` reading
    zero for the canonical signature hash, and the proof frame count
    with `TXPARAM`.
    """
    sender = pre.fund_eoa()
    verifier = accepting_verifier(pre)
    reads = [(frame, param) for frame in range(3) for param in range(3)]
    code = Bytecode()
    for slot, (frame, param) in enumerate(reads):
        code += Op.SSTORE(slot, Op.PROOFPARAM(frame, param))
    code += Op.SSTORE(len(reads), Op.TXPARAM(Spec.TXPARAM_PROOF_COUNT))
    recorder = pre.deploy_contract(code=code + Op.STOP)
    p256 = Frame.proof(P256_SIGNER, msg=DIGEST)
    contract = contract_proof(verifier, msg=None)
    tx = Transaction(
        sender=sender,
        frames=[
            Frame.proof(sender),
            p256,
            contract,
            Frame.verify(),
            Frame.sender(target=recorder, **RECORDER_BUDGET),
        ],
    )
    expected = {
        (0, 0): int.from_bytes(bytes(sender), "big"),
        (0, 1): Spec.SECP256K1_VERIFIER,
        (0, 2): 0,
        (1, 0): int.from_bytes(bytes(P256_SIGNER), "big"),
        (1, 1): Spec.P256_VERIFIER,
        (1, 2): DIGEST,
        (2, 0): 1,
        (2, 1): verifier,
        (2, 2): 0,
    }
    storage: Dict[int, object] = {
        slot: expected[read] for slot, read in enumerate(reads)
    }
    storage[len(reads)] = 3
    state_test(
        pre=pre,
        tx=tx,
        post={recorder: Account(storage=storage)},
    )


def test_proofparam_gas(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
) -> None:
    """
    Charge `PROOFPARAM` its fork price, which the frame's receipt gas,
    derived from its code, pins.
    """
    sender = pre.fund_eoa()
    code = Op.SSTORE(0, Op.PROOFPARAM(0, Spec.PROOFPARAM_VERIFIER)) + Op.STOP
    recorder = pre.deploy_contract(code=code)
    tx = Transaction(
        sender=sender,
        frames=[
            Frame.proof(sender),
            Frame.verify(),
            Frame.sender(target=recorder, code=code),
        ],
    ).resolve_frames(fork)
    state_test(
        pre=pre,
        tx=tx,
        post={recorder: Account(storage={0: Spec.SECP256K1_VERIFIER})},
    )


@pytest.mark.parametrize(
    "frame_index,param",
    [
        pytest.param(1, 0, id="verify_frame"),
        pytest.param(2, 0, id="current_frame"),
        pytest.param(3, 0, id="out_of_range"),
        pytest.param(2**256 - 1, 0, id="max_index"),
        pytest.param(0, 3, id="undefined_param"),
        pytest.param(0, 2**256 - 1, id="max_param"),
    ],
)
def test_proofparam_halts(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    frame_index: int,
    param: int,
) -> None:
    """
    Halt `PROOFPARAM` on a frame that is not a proof frame, an index out
    of range or an undefined parameter, failing the frame alone.
    """
    sender = pre.fund_eoa()
    recorder = pre.deploy_contract(
        code=Op.SSTORE(0, Op.PROOFPARAM(frame_index, param))
        + Op.SSTORE(1, 1)
        + Op.STOP
    )
    tx = Transaction(
        sender=sender,
        frames=[Frame.verify(), Frame.sender(target=recorder)],
    )
    state_test(
        pre=pre,
        tx=tx,
        post={
            sender: Account(nonce=1),
            recorder: Account(storage={}),
        },
    )


@pytest.mark.parametrize(
    "read,halts",
    [
        pytest.param(Op.TXPARAM(Spec.TXPARAM_PROOF_COUNT), False, id="count"),
        *[
            pytest.param(
                Op.PROOFPARAM(0, param), True, id=f"proofparam_{param}"
            )
            for param in range(3)
        ],
    ],
)
def test_proof_introspection_without_proofs(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    read: Bytecode,
    halts: bool,
) -> None:
    """
    Read the proof frames of a transaction that has none, from a contract
    sender: `TXPARAM` counts zero, and `PROOFPARAM` on frame 0 halts,
    failing the frame alone.
    """
    sender = pre.deploy_contract(code=APPROVE_ALL, balance=10**18)
    recorder = pre.deploy_contract(
        code=Op.SSTORE(0, Op.ADD(read, 1)) + Op.STOP
    )
    tx = Transaction(
        sender=sender,
        nonce=1,
        frames=[Frame.verify(), Frame.sender(target=recorder)],
    )
    state_test(
        pre=pre,
        tx=tx,
        post={
            sender: Account(nonce=2),
            recorder: Account(storage={} if halts else {0: 1}),
        },
    )


def test_frameparam_of_proof_frames(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
) -> None:
    """
    Read a proof frame's fields with `FRAMEPARAM`: its full data length,
    its mode and flags, its success, and its full budget as gas used.
    """
    sender = pre.fund_eoa()
    verifier = accepting_verifier(pre)
    proof = contract_proof(
        verifier, proof=b"\x01" * 10, gas_limit=50_000, read=True
    )
    params = {
        Spec.FRAMEPARAM_RESOLVED_TARGET: verifier,
        Spec.FRAMEPARAM_EXECUTION_GAS_LIMIT: 50_000,
        Spec.FRAMEPARAM_MODE: int(Spec.MODE_PROOF),
        Spec.FRAMEPARAM_FLAGS: int(Spec.PROOF_READ_FLAG),
        Spec.FRAMEPARAM_DATA_LENGTH: 74,
        Spec.FRAMEPARAM_STATUS: int(Spec.STATUS_SUCCESS),
        Spec.FRAMEPARAM_STATE_GAS_LIMIT: 0,
        Spec.FRAMEPARAM_EXECUTION_GAS_USED: 50_000,
        Spec.FRAMEPARAM_STATE_GAS_USED: 0,
    }
    code = Bytecode()
    for param in params:
        code += Op.SSTORE(param, Op.FRAMEPARAM(1, param))
    recorder = pre.deploy_contract(code=code + Op.STOP)
    tx = Transaction(
        sender=sender,
        frames=[
            Frame.proof(sender),
            proof,
            Frame.verify(),
            Frame.sender(target=recorder, **RECORDER_BUDGET),
        ],
    )
    state_test(
        pre=pre,
        tx=tx,
        post={recorder: Account(storage=params)},
    )


def readable_sender(pre: Alloc, read: Bytecode) -> Address:
    """
    Deploy a contract sender whose `VERIFY` code runs `read`, then
    approves execution and payment.
    """
    return pre.deploy_contract(code=Op.POP(read) + APPROVE_ALL, balance=10**18)


@pytest.mark.parametrize(
    "read_flag",
    [
        pytest.param(True, id="readable"),
        pytest.param(False, id="unreadable", marks=pytest.mark.exception_test),
    ],
)
@pytest.mark.parametrize(
    "read",
    [
        pytest.param("load_key", id="framedataload_key"),
        pytest.param("load_proof", id="framedataload_proof"),
        pytest.param("load_msg", id="framedataload_zero_msg"),
        pytest.param("load_past_end", id="framedataload_past_end"),
        pytest.param("load_max_offset", id="framedataload_max_offset"),
        pytest.param("copy_empty", id="framedatacopy_zero_length"),
        pytest.param("copy_key", id="framedatacopy_key"),
        pytest.param("copy_proof", id="framedatacopy_proof"),
        pytest.param("copy_past_end", id="framedatacopy_past_end"),
    ],
)
def test_verify_frame_reads_proof(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    read_flag: bool,
    read: str,
) -> None:
    """
    Let a `VERIFY` frame read a proof frame's encoded data only when it
    sets `PROOF_READ_FLAG`; otherwise even a zero-length copy halts,
    invalidating the transaction. The data read is the encoded one: a
    zero `msg` reads as zero, and reads past its end are zero-padded as
    for calldata.
    """
    proof_word = 0x5A
    data_length = Spec.PROOF_CLAIM_LENGTH + 1
    match read:
        case "load_key":
            check: Bytecode = Op.JUMPI(
                0x40, Op.EQ(Op.FRAMEDATALOAD(offset=0, frame_index=0), 1)
            )
        case "load_proof":
            check = Op.JUMPI(
                0x40,
                Op.EQ(
                    Op.FRAMEDATALOAD(offset=64, frame_index=0),
                    proof_word << 248,
                ),
            )
        case "load_msg":
            check = Op.JUMPI(
                0x40, Op.ISZERO(Op.FRAMEDATALOAD(offset=32, frame_index=0))
            )
        case "load_past_end":
            check = Op.JUMPI(
                0x40,
                Op.ISZERO(Op.FRAMEDATALOAD(offset=data_length, frame_index=0)),
            )
        case "load_max_offset":
            check = Op.JUMPI(
                0x40,
                Op.ISZERO(Op.FRAMEDATALOAD(offset=2**256 - 1, frame_index=0)),
            )
        case "copy_empty":
            check = Op.FRAMEDATACOPY(0, 0, 0, 0) + Op.JUMP(0x40)
        case "copy_key":
            check = Op.FRAMEDATACOPY(0, 0, 32, 0) + Op.JUMPI(
                0x40, Op.EQ(Op.MLOAD(0), 1)
            )
        case "copy_past_end":
            check = (
                Op.MSTORE(0, Op.NOT(0))
                + Op.FRAMEDATACOPY(0, data_length - 1, 32, 0)
                + Op.JUMPI(0x40, Op.EQ(Op.MLOAD(0), proof_word << 248))
            )
        case "copy_proof":
            check = Op.FRAMEDATACOPY(0, 64, 1, 0) + Op.JUMPI(
                0x40, Op.EQ(Op.MLOAD(0), proof_word << 248)
            )
        case _:
            raise ValueError(read)
    code = check + Op.REVERT(0, 0)
    assert len(code) <= 0x40
    code = code + Op.JUMPDEST * (0x40 - len(code) + 1) + APPROVE_ALL
    sender = pre.deploy_contract(code=code, balance=10**18)
    target = body_target(pre)
    tx = Transaction(
        sender=sender,
        nonce=1,
        frames=[
            contract_proof(
                accepting_verifier(pre),
                proof=bytes([proof_word]),
                msg=None,
                read=read_flag,
            ),
            Frame.verify(pin_gas=False),
            body(target),
        ],
        error=None if read_flag else INVALID_EXECUTION,
    )
    post = {target: Account(storage={SLOT_EXECUTED: 1 if read_flag else 0})}
    tx = tx.resolve_frames(fork, pin_total_gas=False)
    state_test(pre=pre, tx=tx, post=post)


@pytest.mark.parametrize(
    "read_flag",
    [
        pytest.param(True, id="read_flag"),
        pytest.param(
            False, id="no_read_flag", marks=pytest.mark.exception_test
        ),
    ],
)
def test_verify_frame_reads_proof_in_nested_call(
    state_test: StateTestFiller,
    pre: Alloc,
    read_flag: bool,
) -> None:
    """
    Let a contract that a `VERIFY` frame calls read a readable proof: the
    rule follows the executing transaction frame, not the call depth.
    Without `PROOF_READ_FLAG` the nested read halts, the call fails and
    the account refuses to approve.
    """
    proof_word = 0x5A
    reader = pre.deploy_contract(
        code=Op.MSTORE(0, Op.FRAMEDATALOAD(offset=64, frame_index=0))
        + Op.RETURN(0, 32)
    )
    code = Op.POP(Op.STATICCALL(Op.GAS, reader, 0, 0, 0, 32)) + Conditional(
        condition=Op.EQ(Op.MLOAD(0), proof_word << 248),
        if_true=APPROVE_ALL,
        if_false=Op.REVERT(0, 0),
    )
    sender = pre.deploy_contract(code=code, balance=10**18)
    target = body_target(pre)
    tx = Transaction(
        sender=sender,
        nonce=1,
        frames=[
            contract_proof(
                accepting_verifier(pre),
                proof=bytes([proof_word]),
                msg=None,
                read=read_flag,
            ),
            Frame.verify(),
            Frame.sender(target=target),
        ],
        error=None if read_flag else INVALID_EXECUTION,
    )
    post = {target: Account(storage={SLOT_EXECUTED: 1} if read_flag else {})}
    state_test(pre=pre, tx=tx, post=post)


@pytest.mark.parametrize(
    "mode",
    [pytest.param("sender", id="sender"), pytest.param("default")],
)
@pytest.mark.parametrize(
    "opcode",
    [
        pytest.param("load", id="framedataload"),
        pytest.param("copy", id="framedatacopy"),
    ],
)
def test_non_verify_frame_cannot_read_proof(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    mode: str,
    opcode: str,
) -> None:
    """
    Halt a non-`VERIFY` frame reading a proof frame's data, even one that
    sets `PROOF_READ_FLAG`; the frame fails alone.
    """
    sender = pre.fund_eoa()
    read = (
        Op.POP(Op.FRAMEDATALOAD(offset=0, frame_index=1))
        if opcode == "load"
        else Op.FRAMEDATACOPY(0, 0, 32, 1)
    )
    reader = pre.deploy_contract(code=read + Op.SSTORE(0, 1) + Op.STOP)
    body = (
        Frame.sender(target=reader)
        if mode == "sender"
        else Frame.default(target=reader)
    )
    tx = Transaction(
        sender=sender,
        frames=[
            Frame.proof(sender),
            contract_proof(accepting_verifier(pre), read=True),
            Frame.verify(),
            body,
        ],
    )
    state_test(
        pre=pre,
        tx=tx,
        post={sender: Account(nonce=1), reader: Account(storage={})},
    )


# --- Charging and receipts -------------------------------------------------


def test_receipts_of_several_proof_frames(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
) -> None:
    """
    Prove claims with every verifier precompile and a contract verifier,
    each budgeted above its cost: every proof frame's receipt reports
    success and its full budget, which the payer is charged.
    """
    sender = pre.fund_eoa()
    target = body_target(pre)
    surplus = 7_777
    proofs = [
        Frame.proof(
            pre.fund_eoa(amount=0),
            msg=DIGEST,
            gas_limit=PRECOMPILE_ENTRY_GAS
            + Spec.SECP256K1_VERIFIER_GAS
            + surplus,
        ),
        Frame.proof(
            P256_SIGNER,
            msg=DIGEST,
            gas_limit=PRECOMPILE_ENTRY_GAS + Spec.P256_VERIFIER_GAS + surplus,
        ),
        leansphincs_proof(
            gas_limit=PRECOMPILE_ENTRY_GAS
            + Spec.LEANSPHINCS_VERIFIER_GAS
            + surplus
        ),
        contract_proof(accepting_verifier(pre), gas_limit=90_000),
    ]
    tx = proving_tx(sender, target, proofs)
    expect_outcome(state_test, pre, fork, sender, target, tx, True)


@pytest.mark.parametrize(
    "verifier",
    [
        pytest.param("secp256k1_sig_hash", id="secp256k1_sig_hash"),
        pytest.param("contract", id="contract"),
    ],
)
def test_proof_frames_in_one_block(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
    fork: Fork,
    verifier: str,
) -> None:
    """
    Include two senders' transactions, each proving its sender's
    signature over its own canonical hash, in one block.
    """
    senders = [pre.fund_eoa(), pre.fund_eoa()]
    target = body_target(pre)
    txs = []
    for sender in senders:
        extra = (
            [contract_proof(accepting_verifier(pre))]
            if verifier == "contract"
            else []
        )
        txs.append(
            Transaction(
                sender=sender,
                frames=[
                    Frame.proof(sender),
                    *extra,
                    Frame.verify(),
                    Frame.sender(target=target),
                ],
            )
        )
    blockchain_test(
        pre=pre,
        blocks=[Block(txs=txs)],
        post={
            senders[0]: Account(nonce=1),
            senders[1]: Account(nonce=1),
            target: Account(storage={SLOT_EXECUTED: 1}),
        },
    )


@pytest.mark.parametrize(
    "precompile,valid",
    [
        pytest.param(Address(0x01), True, id="ecrecover"),
        pytest.param(Address(0x04), True, id="identity"),
        pytest.param(Address(0x100), True, id="p256verify"),
        pytest.param(
            Address(0x0A),
            False,
            id="point_evaluation",
            marks=pytest.mark.exception_test,
        ),
    ],
)
def test_other_precompile_as_verifier(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    precompile: Address,
    valid: bool,
) -> None:
    """
    Dispatch a proof frame targeting a precompile other than a verifier
    as an ordinary call: its claim holds whenever the call succeeds,
    since the protocol performs no check of its own.
    """
    sender = pre.fund_eoa()
    target = body_target(pre)
    proof = contract_proof(precompile, proof=b"\x01" * 8)
    tx = proving_tx(
        sender,
        target,
        [proof],
        error=None if valid else INVALID_EXECUTION,
    )
    expect_outcome(state_test, pre, fork, sender, target, tx, valid)
