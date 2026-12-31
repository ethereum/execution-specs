"""
Tests for the `PROOF` frames of
[EIP-8141: Frame Transaction](https://eips.ethereum.org/EIPS/eip-8141).

A proof frame leads the frame list and proves a claim
`(verifier, key, msg)`: its verifier, the frame's resolved target, takes
the claim `k || m || key || msg` followed by the proof, a zero `msg` of 32
or 40 bytes resolved to the signature hash of that length. A protocol
verifier is evaluated natively, and a contract verifier
is called in the pure context. The transaction is invalid unless every
claim holds, and each proof frame is charged its full execution budget.
"""

from enum import StrEnum
from typing import Any, Dict, Iterator, List, Tuple

import pytest
from _pytest.mark.structures import ParameterSet
from execution_testing import (
    EOA,
    Account,
    Address,
    Alloc,
    BalAccountExpectation,
    Block,
    BlockAccessListExpectation,
    BlockchainTestFiller,
    Bytecode,
    Bytes,
    Conditional,
    Environment,
    Fork,
    Frame,
    FrameFlag,
    FrameOutcome,
    GasFee,
    Hash,
    LeanSphincsKey,
    Op,
    Opcode,
    StateTestFiller,
    Transaction,
    TransactionException,
    TransactionTestFiller,
    keccak256,
)
from execution_testing.base_types import HexNumber, encode_claim

from tests.byzantium.eip196_ec_add_mul.spec import Spec as Spec196
from tests.frontier.precompiles.spec import Spec as EcrecoverSpec
from tests.osaka.eip7951_p256verify_precompiles.spec import Spec as Spec7951
from tests.prague.eip7702_set_code_tx.helpers import (
    CodeAt,
    place_code_at,
    with_code_at_precompile,
)

from .helpers import APPROVE_ALL
from .proof_helpers import (
    DIGEST,
    LEANSPHINCS_KEY,
    LEANSPHINCS_PUBLIC_KEY,
    LEANSPHINCS_SIGNATURE,
    LEANSPHINCS_SIGNATURE_PARTS,
    LEANSPHINCS_VECTORS,
    P256_CONTRACT_VERIFIER_CODE,
    P256_SIGNER,
    SECP256K1_NON_RESIDUE_R,
    SECP256K1N,
    SECP256K1P,
    WIDE_DIGEST,
    LeanSphincsVector,
    has_claim,
    high_s_complement,
    p256_key,
    protocol_verifier_proof,
    secp256k1_proof_with_nonce,
    secp256k1_proof_with_recovery_id_2,
    secp256k1_proof_with_s,
    secp256k1_recovered_proof,
    signed_digest,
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

PROTOCOL_VERIFIER_ENTRY_GAS = 100
"""
A protocol verifier's warm access in the proof frame's access sets.
A contract verifier's is the fork's cold account access.
"""

VERIFIER_GAS: Dict[Address, int] = {
    Spec.SECP256K1_VERIFIER: Spec.SECP256K1_VERIFIER_GAS,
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
        msg=WIDE_DIGEST,
        proof=LEANSPHINCS_SIGNATURE,
        target=Spec.LEANSPHINCS_VERIFIER,
    )
    fields.update(overrides)
    return Frame.proof(**fields)  # type: ignore[arg-type]


def digest_proof(pre: Alloc, verifier: Address, **overrides: Any) -> Frame:
    """
    Return a proof frame proving a claim over `DIGEST` with the protocol
    verifier `verifier`; keyword arguments override frame fields.
    """
    return protocol_verifier_proof(
        verifier,
        pre.fund_eoa(amount=0),
        msg=signed_digest(verifier),
        **overrides,
    )


def resolves_literally(msg: bytes) -> bool:
    """
    Return whether a claim's `msg` is itself, rather than a signature
    hash: unless it is 32 or 40 zero bytes.
    """
    return any(msg) or len(msg) not in (32, Spec.WIDE_SIG_HASH_LENGTH)


def claim_body(pre: Alloc, proof: Frame) -> Tuple[Address, Frame]:
    """
    Return a contract recording whether the transaction proves the claim
    of the proof frame `proof`, and the body frame calling it.
    """
    assert proof.target is not None
    claim = bytes(proof.proof_claim)
    key_end = Spec.CLAIM_LENGTHS_SIZE + claim[0]
    key, msg = claim[Spec.CLAIM_LENGTHS_SIZE : key_end], claim[key_end:]
    code = (
        Op.SSTORE(
            SLOT_EXECUTED,
            has_claim(proof.target, key, msg),
        )
        + Op.STOP
    )
    target = pre.deploy_contract(code=code)
    return target, Frame.sender(target=target, code=code)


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
        "behind_a_leading_default",
        id="behind_a_leading_default",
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
    *[
        pytest.param(case, id=case, marks=pytest.mark.exception_test)
        for case in [
            "lengths_only",
            "key_length_only",
            "claim_cut_short",
            "max_lengths_cut_short",
            "zero_lengths",
            "key_31_bytes",
            "key_65_bytes",
            "msg_31_bytes",
            "msg_65_bytes",
            "zero_key",
            "zero_64_byte_key",
        ]
    ],
    pytest.param("max_lengths", id="max_lengths"),
    pytest.param("key_zero_but_last_byte", id="key_zero_but_last_byte"),
    pytest.param("proof_after_max_lengths", id="proof_after_max_lengths"),
    pytest.param(
        "reserved_flag", id="reserved_flag", marks=pytest.mark.exception_test
    ),
    pytest.param(
        "elided_flag", id="elided_flag", marks=pytest.mark.exception_test
    ),
    pytest.param(
        "elided_proof", id="elided_proof", marks=pytest.mark.exception_test
    ),
]
"""
Cases of the static constraints on proof frames, each invalid one marked
as an exception test.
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
        case "behind_a_leading_default":
            frames = [
                Frame.default(target=target),
                Frame.proof(sender),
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
        case "lengths_only":
            proof.data = Bytes(proof.data[: Spec.CLAIM_LENGTHS_SIZE])
        case "key_length_only":
            proof.data = Bytes(proof.data[:1])
        case "claim_cut_short":
            # The claim's last byte is missing, with no proof after it.
            proof.data = Bytes(proof.data[:-1])
        case "max_lengths_cut_short":
            # Longer than the shortest claim, but a byte short of the
            # lengths its own length bytes give.
            proof.data = Bytes(encode_claim(b"\x01" * 64, b"\x02" * 64)[:-1])
        case "zero_lengths":
            proof.data = Bytes(bytes(Spec.CLAIM_LENGTHS_SIZE) + proof.data)
        case "key_31_bytes":
            proof.data = encode_claim(b"\x01" * 31, DIGEST)
        case "key_65_bytes":
            proof.data = encode_claim(b"\x01" * 65, DIGEST)
        case "msg_31_bytes":
            proof.data = encode_claim(Hash(1), b"\x02" * 31)
        case "msg_65_bytes":
            proof.data = encode_claim(Hash(1), b"\x02" * 65)
        case "zero_key":
            proof.data = encode_claim(bytes(32), DIGEST)
        case "zero_64_byte_key":
            proof.data = encode_claim(bytes(64), DIGEST)
        case "max_lengths":
            proof.data = encode_claim(b"\x01" * 64, b"\x02" * 64)
            error = None
        case "key_zero_but_last_byte":
            # Only the whole key being zero is malformed.
            proof.data = encode_claim(bytes(63) + b"\x01", DIGEST)
            error = None
        case "proof_after_max_lengths":
            proof.data = Bytes(
                encode_claim(b"\x01" * 64, b"\x02" * 64) + b"\x03"
            )
            error = None
        case "reserved_flag":
            proof.flags = HexNumber(Spec.RESERVED_FLAG)
        case "elided_flag":
            proof.flags = HexNumber(Spec.ELIDED_FLAG)
        case "elided_proof":
            # The frame as a signature hash preimage holds it.
            proof_length = len(proof.proof_bytes).to_bytes(4, "big")
            proof.data = Bytes(proof.proof_claim + proof_length)
            proof.flags = HexNumber(Spec.ELIDED_FLAG)
        case _:
            raise ValueError(case)

    if case not in (
        "after_verify_frame",
        "after_sender_frame",
        "between_proofs_and_default",
        "behind_a_leading_default",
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
    Check each static constraint on proof frames, with a valid
    counterpart where one exists.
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


# --- Protocol verifiers ----------------------------------------------------


class ProofVariant(StrEnum):
    """
    A proof of the explicit-digest claim of one protocol verifier, valid
    or varied in one way.

    Each protocol verifier has an enum of this type, whose members are its
    cases. Calling a member with a signer returns its proof frame; a
    verifier whose key is fixed by the test ignores the signer.
    """

    @classmethod
    def verifier_name(cls) -> str:
        """Return the verifier's name, which prefixes the case ids."""
        raise NotImplementedError

    @property
    def valid(self) -> bool:
        """Return whether the proof holds."""
        raise NotImplementedError

    def __call__(self, signer: EOA) -> Frame:
        """Return the proof frame of this case."""
        raise NotImplementedError

    def param(self) -> ParameterSet:
        """Return this case's parameter, an exception test if invalid."""
        return pytest.param(
            self,
            id=f"{self.verifier_name()}-{self}",
            marks=[] if self.valid else [pytest.mark.exception_test],
        )

    @classmethod
    def params(cls) -> List[ParameterSet]:
        """Return a parameter for each case."""
        return [variant.param() for variant in cls]


class Secp256k1Proof(ProofVariant):
    """
    Proofs of `DIGEST` signed with secp256k1 by the signer, except in the
    cases whose signature fixes its own key, which ignore the signer.
    """

    VALID = "valid"
    R_ONE = "r_one"
    S_ONE = "s_one"
    S_HALF_ORDER = "s_half_order"
    V_2 = "v_2"
    V_27 = "v_27"
    V_PLUS_27 = "v_plus_27"
    RECOVERY_ID_2 = "recovery_id_2"
    R_ZERO = "r_zero"
    R_ORDER = "r_order"
    R_NOT_ON_CURVE = "r_not_on_curve"
    S_ZERO = "s_zero"
    S_ABOVE_HALF_ORDER = "s_above_half_order"
    HIGH_S = "high_s"
    FLIPPED_V = "flipped_v"
    SHORT = "short"
    LONG = "long"
    SHORT_S_ENCODING = "short_s_encoding"
    OTHER_KEY = "other_key"
    UNPADDED_KEY_HIGH_BYTES = "unpadded_key_high_bytes"
    OTHER_MSG = "other_msg"
    # The verifier takes a 32-byte `key` and `msg` only.
    LONG_KEY = "long_key"
    LONG_MSG = "long_msg"
    WIDE_MSG = "wide_msg"
    # The same 129 bytes of key, `msg` and signature, split otherwise by
    # the length bytes, so the input keeps its length.
    KEY_32_MSG_33 = "key_32_msg_33"
    KEY_33_MSG_32 = "key_33_msg_32"

    @classmethod
    def verifier_name(cls) -> str:
        """Return the verifier's name, which prefixes the case ids."""
        return "secp256k1"

    @property
    def valid(self) -> bool:
        """Return whether the proof holds."""
        return self in (
            Secp256k1Proof.VALID,
            Secp256k1Proof.R_ONE,
            Secp256k1Proof.S_ONE,
            Secp256k1Proof.S_HALF_ORDER,
        )

    def __call__(self, signer: EOA) -> Frame:
        """Return the proof frame of this case."""
        frame = Frame.proof(signer, msg=DIGEST)
        proof = bytes(frame.proof_bytes)
        key = bytes(frame.proof_claim[2:34])
        msg = bytes(DIGEST)
        match self:
            case Secp256k1Proof.VALID:
                return frame
            case Secp256k1Proof.R_ONE:
                # The least `r` the canonical range admits, with `s` off
                # its own bound. No known nonce gives `r = 1`, so the key
                # is the one the signature recovers.
                key, proof = secp256k1_recovered_proof(v=0, r=1, s=2)
            case Secp256k1Proof.S_ONE:
                # The least `s` the canonical range admits.
                key, proof = secp256k1_proof_with_s(1)
            case Secp256k1Proof.V_2:
                # Non-overflow `r` (`r + N >= P`); `RECOVERY_ID_2` covers
                # `r + N < P`.
                assert (
                    int.from_bytes(proof[1:33], "big") + SECP256K1N
                    >= SECP256K1P
                )
                proof = tampered_secp256k1(proof, v=2)
            case Secp256k1Proof.V_27:
                proof = tampered_secp256k1(proof, v=27)
            case Secp256k1Proof.V_PLUS_27:
                # The recovery id as `ecrecover` takes it, with the parity
                # the signature has.
                proof = tampered_secp256k1(proof, v=proof[0] + 27)
            case Secp256k1Proof.RECOVERY_ID_2:
                # A signature that recovers its key, but only with a
                # recovery id out of range.
                key, proof = secp256k1_proof_with_recovery_id_2()
            case Secp256k1Proof.R_ZERO:
                proof = tampered_secp256k1(proof, r=0)
            case Secp256k1Proof.R_ORDER:
                proof = tampered_secp256k1(proof, r=SECP256K1N)
            case Secp256k1Proof.R_NOT_ON_CURVE:
                proof = tampered_secp256k1(proof, r=SECP256K1_NON_RESIDUE_R)
            case Secp256k1Proof.S_ZERO:
                proof = tampered_secp256k1(proof, s=0)
            case Secp256k1Proof.S_HALF_ORDER:
                # The highest `s` the low-`s` rule admits.
                key, proof = secp256k1_proof_with_s(SECP256K1N // 2)
            case Secp256k1Proof.S_ABOVE_HALF_ORDER:
                # The high-`s` complement of `S_HALF_ORDER` has
                # `s = N // 2 + 1` and still recovers its key.
                key, proof = secp256k1_proof_with_s(SECP256K1N // 2)
                proof = high_s_complement(proof)
                assert (
                    int.from_bytes(proof[33:65], "big") == SECP256K1N // 2 + 1
                )
            case Secp256k1Proof.HIGH_S:
                proof = high_s_complement(proof)
            case Secp256k1Proof.FLIPPED_V:
                proof = tampered_secp256k1(proof, v=proof[0] ^ 1)
            case Secp256k1Proof.SHORT:
                # A valid signature whose `s` ends in a zero byte, sent
                # without that trailing byte: right-zero-padding still
                # recovers its key.
                key, proof = secp256k1_proof_with_s(256)
                assert proof[64] == 0
                proof = proof[:64]
            case Secp256k1Proof.LONG:
                proof = proof + b"\x00"
            case Secp256k1Proof.SHORT_S_ENCODING:
                # A valid signature whose `s` fits in 31 bytes, sent without
                # the leading zero byte of `s`: big-endian parsing of the
                # short slice still recovers its key.
                key, proof = secp256k1_proof_with_s(2**248 - 1)
                assert proof[33] == 0
                proof = proof[:33] + proof[34:]
            case Secp256k1Proof.OTHER_KEY:
                key = bytes(Address(0x1234)).rjust(32, b"\x00")
            case Secp256k1Proof.UNPADDED_KEY_HIGH_BYTES:
                key = b"\x01" + key[1:]
            case Secp256k1Proof.OTHER_MSG:
                msg = bytes(Hash(2))
            case Secp256k1Proof.LONG_KEY:
                key = b"\x00" + key
            case Secp256k1Proof.LONG_MSG:
                msg = msg + b"\x00"
            case Secp256k1Proof.WIDE_MSG:
                # The signed digest followed by eight more bytes.
                msg = msg + bytes(range(1, 9))
            case Secp256k1Proof.KEY_32_MSG_33:
                msg, proof = msg + proof[:1], proof[1:]
            case Secp256k1Proof.KEY_33_MSG_32:
                joined = key + msg + proof
                key, msg, proof = joined[:33], joined[33:65], joined[65:]
            case _:
                raise ValueError(self)
        frame.data = Bytes(encode_claim(key, msg) + proof)
        return frame


def with_flipped_bit(data: bytes, at: int) -> bytes:
    """Return `data` with the lowest bit of its byte `at` flipped."""
    at %= len(data)
    return data[:at] + bytes([data[at] ^ 1]) + data[at + 1 :]


class LeanSphincsProof(ProofVariant):
    """
    Proofs of `WIDE_DIGEST` signed by `LEANSPHINCS_KEY`, and the vectors
    of `LEANSPHINCS_VECTORS`. The claim's key is the public key itself,
    so a case replacing the public key names the replacement, and the
    signature's own checks are reached.
    """

    VALID = "valid"

    # The vectors, by their names in `LEANSPHINCS_VECTORS`.
    SECOND_COUNTER = "second_counter"
    COUNTER = "counter"
    TOP_LEAF_FFFFF = "top_leaf_fffff"
    SUM_ABOVE_LAYER0 = "sum_above_layer0"
    SUM_BELOW_LAYER2 = "sum_below_layer2"
    ROOT_BIT159 = "root_bit159"

    # A bit flipped at the start of each part of the signature, by the
    # part's name in `LEANSPHINCS_SIGNATURE_PARTS`.
    FLIPPED_RANDOMIZER = "flipped_randomizer"
    FLIPPED_FORS_SECRET = "flipped_fors_secret"
    FLIPPED_FORS_PATH = "flipped_fors_path"
    FLIPPED_COUNTER_0 = "flipped_counter_0"
    FLIPPED_CHAIN_0 = "flipped_chain_0"
    FLIPPED_PATH_0 = "flipped_path_0"
    FLIPPED_COUNTER_1 = "flipped_counter_1"
    FLIPPED_CHAIN_1 = "flipped_chain_1"
    FLIPPED_PATH_1 = "flipped_path_1"
    FLIPPED_COUNTER_2 = "flipped_counter_2"
    FLIPPED_CHAIN_2 = "flipped_chain_2"
    FLIPPED_PATH_2 = "flipped_path_2"

    FLIPPED_LAST_BYTE = "flipped_last_byte"
    # Every string of the right lengths decodes, even these.
    ZERO_SIGNATURE = "zero_signature"
    MAX_SIGNATURE = "max_signature"
    ZERO_PUBLIC_KEY_SEED = "zero_public_key_seed"
    MAX_PUBLIC_KEY = "max_public_key"
    SHORT = "short"
    LONG = "long"
    # The proof is the signature alone, without the public key.
    PUBLIC_KEY_BEFORE_SIGNATURE = "public_key_before_signature"
    PUBLIC_KEY_AFTER_SIGNATURE = "public_key_after_signature"
    OTHER_KEY = "other_key"
    FLIPPED_PUBLIC_KEY_SEED = "flipped_public_key_seed"
    FLIPPED_PUBLIC_KEY_ROOT = "flipped_public_key_root"
    # The verifier takes a key of the public key's length only.
    PUBLIC_KEY_START_AS_KEY = "public_key_start_as_key"
    PUBLIC_KEY_END_AS_KEY = "public_key_end_as_key"
    HASHED_PUBLIC_KEY_AS_KEY = "hashed_public_key_as_key"
    PADDED_PUBLIC_KEY_AS_KEY = "padded_public_key_as_key"
    OTHER_MSG = "other_msg"
    # The verifier takes a 40-byte `msg` only, signed as it is: not one
    # signed padded to 40 bytes, nor one longer than the signed bytes.
    PADDED_SHORT_MSG = "padded_short_msg"
    MSG_41_BYTES = "msg_41_bytes"
    # The same 80 bytes of key and `msg`, split otherwise by the length
    # bytes.
    KEY_32_MSG_48 = "key_32_msg_48"
    KEY_48_MSG_32 = "key_48_msg_32"
    # The valid input with one length byte raised: only that byte tells
    # it apart from the valid input.
    KEY_40_MSG_41 = "key_40_msg_41"
    KEY_41_MSG_40 = "key_41_msg_40"

    @classmethod
    def verifier_name(cls) -> str:
        """Return the verifier's name, which prefixes the case ids."""
        return "leansphincs"

    @property
    def valid(self) -> bool:
        """Return whether the proof holds."""
        if self in LEANSPHINCS_VECTOR_PROOFS:
            return LEANSPHINCS_VECTOR_PROOFS[self].valid
        return self is LeanSphincsProof.VALID

    def __call__(self, signer: EOA) -> Frame:  # noqa: ARG002
        """Return `LEANSPHINCS_KEY`'s proof frame of this case."""
        signature = bytes(LEANSPHINCS_SIGNATURE)
        public_key = bytes(LEANSPHINCS_PUBLIC_KEY)
        key = public_key
        msg = bytes(WIDE_DIGEST)
        proof_prefix = proof_suffix = b""
        if self in LEANSPHINCS_VECTOR_PROOFS:
            vector = LEANSPHINCS_VECTOR_PROOFS[self]
            msg = bytes(vector.message)
            key = bytes(vector.public_key)
            signature = bytes(vector.signature)
        elif self in LEANSPHINCS_FLIPPED_PART_PROOFS:
            signature = with_flipped_bit(
                signature, LEANSPHINCS_FLIPPED_PART_PROOFS[self]
            )
        else:
            match self:
                case LeanSphincsProof.VALID:
                    return leansphincs_proof()
                case LeanSphincsProof.FLIPPED_LAST_BYTE:
                    signature = with_flipped_bit(signature, -1)
                case LeanSphincsProof.ZERO_SIGNATURE:
                    signature = bytes(len(signature))
                case LeanSphincsProof.MAX_SIGNATURE:
                    signature = b"\xff" * len(signature)
                case LeanSphincsProof.ZERO_PUBLIC_KEY_SEED:
                    # A zero key is malformed, so only the seed, the
                    # first half of the public key, is zero.
                    seed_length = len(public_key) // 2
                    key = bytes(seed_length) + key[seed_length:]
                case LeanSphincsProof.MAX_PUBLIC_KEY:
                    key = b"\xff" * len(public_key)
                case LeanSphincsProof.SHORT:
                    signature = signature[:-1]
                case LeanSphincsProof.LONG:
                    signature = signature + b"\x00"
                case LeanSphincsProof.PUBLIC_KEY_BEFORE_SIGNATURE:
                    proof_prefix = public_key
                case LeanSphincsProof.PUBLIC_KEY_AFTER_SIGNATURE:
                    proof_suffix = public_key
                case LeanSphincsProof.OTHER_KEY:
                    key = bytes(LeanSphincsKey(b"\x22" * 32))
                case LeanSphincsProof.FLIPPED_PUBLIC_KEY_SEED:
                    key = with_flipped_bit(public_key, 0)
                case LeanSphincsProof.FLIPPED_PUBLIC_KEY_ROOT:
                    key = with_flipped_bit(public_key, -1)
                case LeanSphincsProof.PUBLIC_KEY_START_AS_KEY:
                    key = public_key[:32]
                case LeanSphincsProof.PUBLIC_KEY_END_AS_KEY:
                    key = public_key[-32:]
                case LeanSphincsProof.HASHED_PUBLIC_KEY_AS_KEY:
                    key = bytes(keccak256(public_key))
                case LeanSphincsProof.PADDED_PUBLIC_KEY_AS_KEY:
                    key = b"\x00" + public_key
                case LeanSphincsProof.OTHER_MSG:
                    msg = bytes(Hash(2)) + msg[32:]
                case LeanSphincsProof.PADDED_SHORT_MSG:
                    msg = msg[:32]
                    signature = bytes(
                        LEANSPHINCS_KEY.sign_message(msg + bytes(8))
                    )
                case LeanSphincsProof.MSG_41_BYTES:
                    msg = msg + b"\x00"
                case LeanSphincsProof.KEY_32_MSG_48:
                    key, msg = (key + msg)[:32], (key + msg)[32:]
                case LeanSphincsProof.KEY_48_MSG_32:
                    key, msg = (key + msg)[:48], (key + msg)[48:]
                case LeanSphincsProof.KEY_40_MSG_41:
                    msg, signature = msg + signature[:1], signature[1:]
                case LeanSphincsProof.KEY_41_MSG_40:
                    key, msg, signature = (
                        key + msg[:1],
                        msg[1:] + signature[:1],
                        signature[1:],
                    )
                case _:
                    raise ValueError(self)
        return leansphincs_proof(
            key=key, msg=msg, proof=proof_prefix + signature + proof_suffix
        )


LEANSPHINCS_VECTOR_PROOFS: Dict[LeanSphincsProof, LeanSphincsVector] = {
    LeanSphincsProof(name): vector
    for name, vector in LEANSPHINCS_VECTORS.items()
}
"""The vector of each `LeanSphincsProof` case that is one."""

LEANSPHINCS_FLIPPED_PART_PROOFS: Dict[LeanSphincsProof, int] = {
    LeanSphincsProof(f"flipped_{part}"): offset
    for part, offset in LEANSPHINCS_SIGNATURE_PARTS.items()
}
"""
The offset of the bit each `LeanSphincsProof` case flipping a part of
the signature flips.
"""


@pytest.mark.parametrize(
    "variant",
    [
        *Secp256k1Proof.params(),
        *LeanSphincsProof.params(),
    ],
)
def test_protocol_verifier_claims(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    variant: ProofVariant,
) -> None:
    """
    Prove an explicit-digest claim with each protocol verifier: a valid
    proof holds, and every malformed or invalid one invalidates the
    transaction.
    """
    sender = pre.fund_eoa()
    target = body_target(pre)
    proof = variant(pre.fund_eoa(amount=0))
    tx = proving_tx(
        sender,
        target,
        [proof],
        error=None if variant.valid else INVALID_EXECUTION,
    )
    expect_outcome(state_test, pre, fork, sender, target, tx, variant.valid)


class ZeroMsgSignature(StrEnum):
    """What the proof of a claim with a zero `msg` is a signature of."""

    SIG_HASH = "signs_sig_hash"
    """
    The signature hash, cut to the signer's message length: the only
    proof that holds, and only if `msg` has the signer's length too.
    """

    ZERO_MSG = "signs_zero_msg"
    """Zero bytes of the signer's message length, taken literally."""

    PADDED_SIG_HASH = "signs_padded_sig_hash"
    """
    The signature hash cut to the claim's `msg` length, then right-padded
    with zero bytes to the signer's message length.
    """


class PaddingSigner:
    """
    A signer of messages shorter than its key's: it right-pads each with
    zero bytes to the key's message length before signing.
    """

    def __init__(self, signer: LeanSphincsKey, message_length: int) -> None:
        self.signer = signer
        self.message_length = message_length
        self.signature_length = signer.signature_length
        self.proof_verifier = signer.proof_verifier

    def __bytes__(self) -> bytes:
        """Return the key of the claims the padded key proves."""
        return bytes(self.signer)

    def sign_message(self, message: bytes) -> Bytes:
        """Sign `message` padded to the key's message length."""
        assert len(message) == self.message_length
        padding = bytes(self.signer.message_length - len(message))
        return self.signer.sign_message(message + padding)


ZERO_MSG_SIGNER_LENGTHS: Dict[Address, int] = {
    Spec.SECP256K1_VERIFIER: EOA.message_length,
    Spec.LEANSPHINCS_VERIFIER: LeanSphincsKey.message_length,
}
"""The message length each protocol verifier's signer signs."""


def zero_msg_case(
    verifier: Address, msg_length: int, signature: ZeroMsgSignature
) -> ParameterSet:
    """
    Return the case of a claim with a zero `msg` of `msg_length` bytes
    under `verifier`, proved by `signature`, marked as an exception test
    unless it holds.
    """
    name = (
        "secp256k1" if verifier == Spec.SECP256K1_VERIFIER else "leansphincs"
    )
    valid = (
        msg_length == ZERO_MSG_SIGNER_LENGTHS[verifier]
        and signature == ZeroMsgSignature.SIG_HASH
    )
    return pytest.param(
        verifier,
        msg_length,
        signature,
        valid,
        id=f"{name}-msg_{msg_length}-{signature}",
        marks=() if valid else pytest.mark.exception_test,
    )


@pytest.mark.parametrize(
    "verifier,msg_length,signature,valid",
    [
        zero_msg_case(Spec.SECP256K1_VERIFIER, 32, ZeroMsgSignature.SIG_HASH),
        zero_msg_case(Spec.SECP256K1_VERIFIER, 32, ZeroMsgSignature.ZERO_MSG),
        # Resolved to the 40-byte hash, then cut to its first 32 bytes.
        zero_msg_case(Spec.SECP256K1_VERIFIER, 40, ZeroMsgSignature.SIG_HASH),
        # Cut to 32 zero bytes, then resolved to the 32-byte hash.
        zero_msg_case(Spec.SECP256K1_VERIFIER, 33, ZeroMsgSignature.SIG_HASH),
        zero_msg_case(
            Spec.LEANSPHINCS_VERIFIER, 40, ZeroMsgSignature.SIG_HASH
        ),
        zero_msg_case(
            Spec.LEANSPHINCS_VERIFIER, 40, ZeroMsgSignature.ZERO_MSG
        ),
        # Resolved like a 40-byte zero `msg`, or cut to 40 bytes first.
        zero_msg_case(
            Spec.LEANSPHINCS_VERIFIER, 41, ZeroMsgSignature.SIG_HASH
        ),
        # Cut to the 40 zero bytes the proof signs.
        zero_msg_case(
            Spec.LEANSPHINCS_VERIFIER, 41, ZeroMsgSignature.ZERO_MSG
        ),
        # Padded to the 40 zero bytes the proof signs.
        zero_msg_case(
            Spec.LEANSPHINCS_VERIFIER, 39, ZeroMsgSignature.ZERO_MSG
        ),
        # Resolved to the 32-byte hash, then padded to 40 bytes.
        zero_msg_case(
            Spec.LEANSPHINCS_VERIFIER, 32, ZeroMsgSignature.PADDED_SIG_HASH
        ),
    ],
)
def test_protocol_verifier_zero_msg_lengths(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    verifier: Address,
    msg_length: int,
    signature: ZeroMsgSignature,
    valid: bool,
) -> None:
    """
    Prove a claim with a zero `msg` with each protocol verifier. Only a
    `msg` of the verifier's own length, standing for the signature hash
    of that length, and a proof signing that hash hold.

    The invalid cases target a client that resolves or verifies a zero
    `msg` of the wrong length as if it had the verifier's: each proof
    signs exactly what such a client would verify, so only checking the
    claim's lengths rejects it.
    """
    sender = pre.fund_eoa()
    target = body_target(pre)
    signer: EOA | LeanSphincsKey = (
        pre.fund_eoa(amount=0)
        if verifier == Spec.SECP256K1_VERIFIER
        else LEANSPHINCS_KEY
    )
    assert signer.proof_verifier == verifier
    assert signer.message_length == ZERO_MSG_SIGNER_LENGTHS[verifier]

    if signature == ZeroMsgSignature.SIG_HASH:
        # Filled in over the signature hash when the transaction is signed.
        proof_bytes = bytes(signer.signature_length)
        signed_by: Any = signer
    elif signature == ZeroMsgSignature.ZERO_MSG:
        proof_bytes = signer.sign_message(bytes(signer.message_length))
        signed_by = None
    elif signature == ZeroMsgSignature.PADDED_SIG_HASH:
        assert isinstance(signer, LeanSphincsKey)
        proof_bytes = bytes(signer.signature_length)
        signed_by = PaddingSigner(signer, msg_length)
    else:
        raise ValueError(signature)

    proof = Frame.proof(signer, msg=bytes(msg_length), proof=proof_bytes)
    proof.signed_by = signed_by
    tx = proving_tx(
        sender,
        target,
        [proof],
        error=None if valid else INVALID_EXECUTION,
    )
    expect_outcome(state_test, pre, fork, sender, target, tx, valid)


REPRESENTATIVE_CLAIM_FAILURES = [
    *(
        variant.param()
        for variant in (
            Secp256k1Proof.OTHER_KEY,
            LeanSphincsProof.OTHER_KEY,
        )
    ),
    pytest.param(
        "budget_one_short",
        id="secp256k1-budget_one_short",
        marks=pytest.mark.exception_test,
    ),
]
"""
Failing claims, decidable without state, that only running the verifier
or metering its gas can reject: one under another key for each protocol
verifier, and one budgeted a gas short.
"""

CLAIM_FAILURES = [
    *(
        variant.param()
        for variant in (
            Secp256k1Proof.SHORT_S_ENCODING,
            Secp256k1Proof.RECOVERY_ID_2,
            LeanSphincsProof.SHORT,
        )
    ),
    *REPRESENTATIVE_CLAIM_FAILURES,
]
"""
Protocol verifier proof frames whose claims do not hold, decidable
without state.
"""

FRAME_FAILURES = [
    *CLAIM_FAILURES,
    pytest.param(
        "verify_frame_fails",
        id="verify_frame_fails",
        marks=pytest.mark.exception_test,
    ),
]
"""
Ways running the frames of a transaction invalidates it: a proof frame
whose claim does not hold, or a failing `VERIFY` frame.
"""

PROOF_FRAME_STATIC_VIOLATIONS = [
    pytest.param("proof_state_gas", id="proof_frame_with_state_gas"),
    pytest.param("proof_flags", id="proof_frame_with_flags"),
    pytest.param("proof_value", id="proof_frame_with_value"),
    pytest.param("proof_zero_key", id="proof_frame_with_zero_key"),
    pytest.param("proof_long_key", id="proof_frame_with_long_key"),
]
"""
Static constraints broken on the last of the leading proof frames after
a failing claim, so a client that checks them only as each proof frame
starts fails the claim first.
"""

POST_VERIFY_STATIC_VIOLATIONS = [
    pytest.param("proof_after_verify", id="proof_frame_after_verify"),
    pytest.param("atomic_flag_on_last_frame", id="atomic_flag_on_last_frame"),
]
"""
Static constraints broken on a frame after the `VERIFY` frame (an
out-of-order proof frame or the last frame), so a client that checks
them only as each frame starts fails any earlier claim or `VERIFY`
frame first.
"""


def frame_failure_tx(
    pre: Alloc,
    failure: ProofVariant | str,
    static_violation: str,
) -> Tuple[EOA, Address, Transaction]:
    """
    Return a sender, the target its body writes to, and a transaction
    whose frames fail as `failure` says and that breaks
    `static_violation`.
    """
    sender = pre.fund_eoa()
    target = body_target(pre)
    match failure:
        case ProofVariant():
            proofs = [Frame.proof(sender), failure(pre.fund_eoa(amount=0))]
        case "budget_one_short":
            # A claim that holds, budgeted one gas short of its verifier.
            gas_limit = (
                PROTOCOL_VERIFIER_ENTRY_GAS
                + VERIFIER_GAS[Spec.SECP256K1_VERIFIER]
                - 1
            )
            short = Frame.proof(
                pre.fund_eoa(amount=0), msg=DIGEST, gas_limit=gas_limit
            )
            proofs = [Frame.proof(sender), short]
        case "verify_frame_fails":
            # A claim that holds, but over an explicit digest rather than
            # the signature hash, so the sender's default code refuses to
            # approve.
            proofs = [Frame.proof(sender, msg=DIGEST)]
        case _:
            raise ValueError(failure)
    frames = [*proofs, Frame.verify(), body(target)]

    match static_violation:
        case "proof_state_gas":
            # A last proof frame whose claim holds, after any that fails.
            late = Frame.proof(pre.fund_eoa(amount=0), msg=DIGEST)
            late.state_gas_limit = HexNumber(1)
            frames.insert(len(proofs), late)
        case "proof_flags":
            # Approving payment: the other flags break rules of their own
            # here, as approving execution needs the sender as target and
            # an atomic batch cannot run into the `VERIFY` frame.
            late = Frame.proof(pre.fund_eoa(amount=0), msg=DIGEST)
            late.flags = HexNumber(FrameFlag.APPROVE_PAYMENT)
            frames.insert(len(proofs), late)
        case "proof_value":
            late = Frame.proof(pre.fund_eoa(amount=0), msg=DIGEST)
            late.value = HexNumber(1)
            frames.insert(len(proofs), late)
        case "proof_zero_key":
            late = Frame.proof(
                pre.fund_eoa(amount=0), key=bytes(32), msg=DIGEST
            )
            frames.insert(len(proofs), late)
        case "proof_long_key":
            # A key one byte longer than a claim field may be.
            late = Frame.proof(
                pre.fund_eoa(amount=0),
                key=b"\x01" * (Spec.MAX_CLAIM_FIELD_LENGTH + 1),
                msg=DIGEST,
            )
            frames.insert(len(proofs), late)
        case "proof_after_verify":
            # After the `VERIFY` frame, so a failing one runs first too.
            late = Frame.proof(pre.fund_eoa(amount=0), msg=DIGEST)
            frames.insert(len(proofs) + 1, late)
        case "atomic_flag_on_last_frame":
            frames[-1].flags = HexNumber(FrameFlag.ATOMIC_BATCH)
        case _:
            raise ValueError(static_violation)

    tx = Transaction(sender=sender, frames=frames, error=INVALID_FORMAT)
    return sender, target, tx


@pytest.mark.parametrize("static_violation", POST_VERIFY_STATIC_VIOLATIONS)
@pytest.mark.parametrize("failure", FRAME_FAILURES)
def test_static_constraint_checked_before_frames(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    failure: ProofVariant | str,
    static_violation: str,
) -> None:
    """
    Reject a transaction breaking a static constraint after the `VERIFY`
    frame for that violation, even when running an earlier claim or
    `VERIFY` frame would also invalidate it.
    """
    sender, target, tx = frame_failure_tx(pre, failure, static_violation)
    expect_outcome(state_test, pre, fork, sender, target, tx, False)


@pytest.mark.parametrize("static_violation", POST_VERIFY_STATIC_VIOLATIONS)
@pytest.mark.parametrize("failure", CLAIM_FAILURES)
def test_static_constraint_checked_before_frames_transaction(
    transaction_test: TransactionTestFiller,
    pre: Alloc,
    fork: Fork,
    failure: ProofVariant | str,
    static_violation: str,
) -> None:
    """
    Assert the static-violation verdicts of
    `test_static_constraint_checked_before_frames` on the transaction
    itself rather than on a block containing it, for the claims a client
    can check without state; sharing the state test's helper keeps these
    expectations checked against the reference spec.
    """
    _, _, tx = frame_failure_tx(pre, failure, static_violation)
    transaction_test(pre=pre, tx=tx.resolve_frames(fork))


@pytest.mark.parametrize("static_violation", PROOF_FRAME_STATIC_VIOLATIONS)
@pytest.mark.parametrize("failure", REPRESENTATIVE_CLAIM_FAILURES)
def test_proof_frame_rule_checked_before_claims(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    failure: ProofVariant | str,
    static_violation: str,
) -> None:
    """
    Reject a transaction whose last proof frame breaks a static rule for
    that violation, even when an earlier proof frame's claim fails.
    """
    sender, target, tx = frame_failure_tx(pre, failure, static_violation)
    expect_outcome(state_test, pre, fork, sender, target, tx, False)


@pytest.mark.parametrize("static_violation", PROOF_FRAME_STATIC_VIOLATIONS)
@pytest.mark.parametrize("failure", REPRESENTATIVE_CLAIM_FAILURES)
def test_proof_frame_rule_checked_before_claims_transaction(
    transaction_test: TransactionTestFiller,
    pre: Alloc,
    fork: Fork,
    failure: ProofVariant | str,
    static_violation: str,
) -> None:
    """
    Assert the static-violation verdicts of
    `test_proof_frame_rule_checked_before_claims` on the transaction
    itself rather than on a block containing it; sharing the state
    test's helper keeps these expectations checked against the reference
    spec.
    """
    _, _, tx = frame_failure_tx(pre, failure, static_violation)
    transaction_test(pre=pre, tx=tx.resolve_frames(fork))


PROTOCOL_VERIFIER_CLAIM_SHAPE_CASES = [
    pytest.param("empty_data", id="empty_data"),
    pytest.param("key_31_bytes", id="key_31_bytes"),
    pytest.param("claim_cut_short", id="claim_cut_short"),
    pytest.param("zero_key", id="zero_key"),
    pytest.param("zero_key_and_short_proof", id="zero_key_and_short_proof"),
]
"""
Static claim-shape violations on a protocol-verifier proof frame, where
a verifier check run first would report an execution failure instead.
"""


def protocol_verifier_claim_shape_tx(
    pre: Alloc,
    protocol_verifier: Address,
    case: str,
) -> Tuple[EOA, Address, Transaction]:
    """
    Return a sender, its body target, and a transaction whose
    protocol-verifier proof frame violates the static claim-shape rule
    `case`, or holds its claim alone for `claim_only`.
    """
    sender = pre.fund_eoa()
    target = body_target(pre)
    proof = digest_proof(pre, protocol_verifier)
    claim, proof_bytes = bytes(proof.proof_claim), bytes(proof.proof_bytes)
    key_end = Spec.CLAIM_LENGTHS_SIZE + claim[0]
    key, msg = claim[Spec.CLAIM_LENGTHS_SIZE : key_end], claim[key_end:]
    error = INVALID_FORMAT
    match case:
        case "empty_data":
            proof.data = Bytes(b"")
        case "key_31_bytes":
            proof.data = Bytes(encode_claim(b"\x01" * 31, msg) + proof_bytes)
        case "claim_cut_short":
            # The claim's last byte is missing, with no proof after it.
            proof.data = Bytes(claim[:-1])
        case "zero_key":
            proof.data = Bytes(
                encode_claim(bytes(len(key)), msg) + proof_bytes
            )
        case "zero_key_and_short_proof":
            # Also breaks the verifier's input length, catching a client
            # that checks the verifier's input length before `key != 0`.
            proof.data = Bytes(
                encode_claim(bytes(len(key)), msg) + proof_bytes[:-1]
            )
        case "claim_only":
            # Every static rule holds; the verifier rejects the missing
            # proof.
            proof.data = Bytes(claim)
            error = INVALID_EXECUTION
        case _:
            raise ValueError(case)
    tx = proving_tx(sender, target, [proof], error=error)
    return sender, target, tx


@pytest.mark.exception_test
@pytest.mark.with_all_protocol_verifiers
@pytest.mark.parametrize(
    "case",
    [
        *PROTOCOL_VERIFIER_CLAIM_SHAPE_CASES,
        pytest.param("claim_only", id="claim_only"),
    ],
)
def test_protocol_verifier_claim_shape_constraints(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    protocol_verifier: Address,
    case: str,
) -> None:
    """
    Reject a protocol-verifier proof frame whose claim breaks a static
    rule with a format error, not a verifier failure; holding its claim
    alone, the frame passes those rules and fails in its verifier.
    """
    sender, target, tx = protocol_verifier_claim_shape_tx(
        pre, protocol_verifier, case
    )
    expect_outcome(state_test, pre, fork, sender, target, tx, False)


@pytest.mark.exception_test
@pytest.mark.with_all_protocol_verifiers
@pytest.mark.parametrize("case", PROTOCOL_VERIFIER_CLAIM_SHAPE_CASES)
def test_protocol_verifier_claim_shape_constraints_transaction(
    transaction_test: TransactionTestFiller,
    pre: Alloc,
    fork: Fork,
    protocol_verifier: Address,
    case: str,
) -> None:
    """
    Assert the static-violation verdicts of
    `test_protocol_verifier_claim_shape_constraints` on the transaction
    itself rather than on a block containing it; sharing the state
    test's helper keeps these expectations checked against the reference
    spec.
    """
    _, _, tx = protocol_verifier_claim_shape_tx(pre, protocol_verifier, case)
    transaction_test(pre=pre, tx=tx.resolve_frames(fork))


@pytest.mark.parametrize(
    "verifier",
    [
        pytest.param(Spec.SECP256K1_VERIFIER, id="secp256k1"),
        pytest.param(Spec.LEANSPHINCS_VERIFIER, id="leansphincs"),
    ],
)
@pytest.mark.parametrize(
    "gas_delta",
    [
        pytest.param(None, id="no_budget", marks=pytest.mark.exception_test),
        pytest.param(-1, id="one_short", marks=pytest.mark.exception_test),
        pytest.param(0, id="exact"),
        pytest.param(10_000, id="surplus"),
    ],
)
def test_protocol_verifier_gas(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    verifier: Address,
    gas_delta: int | None,
) -> None:
    """
    Budget a protocol verifier's proof frame around its warm access
    plus the verifier's cost: one gas short fails the claim, as does no
    budget at all, and any budget that suffices is charged in full.
    """
    sender = pre.fund_eoa()
    target = body_target(pre)
    if gas_delta is None:
        # Not even the entry access is covered.
        gas_limit = 0
    else:
        gas_limit = (
            PROTOCOL_VERIFIER_ENTRY_GAS + VERIFIER_GAS[verifier] + gas_delta
        )
    if verifier == Spec.SECP256K1_VERIFIER:
        proof = Frame.proof(
            pre.fund_eoa(amount=0), msg=DIGEST, gas_limit=gas_limit
        )
    else:
        proof = leansphincs_proof(gas_limit=gas_limit)
    valid = gas_delta is not None and gas_delta >= 0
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


@pytest.mark.with_all_protocol_verifiers
@pytest.mark.parametrize(
    "gas_delta",
    [
        pytest.param(-1, id="one_short", marks=pytest.mark.exception_test),
        pytest.param(0, id="exact"),
    ],
)
def test_protocol_verifier_charged_in_each_proof_frame(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    protocol_verifier: Address,
    gas_delta: int,
) -> None:
    """
    Prove one claim in two proof frames of the same protocol verifier:
    the repeated claim is valid and `HASCLAIM` finds it, and the second
    frame is charged the warm entry access and the verifier's cost
    again, against access sets of its own.
    """
    sender = pre.fund_eoa()
    first = digest_proof(pre, protocol_verifier)
    # A protocol verifier's proof frame is budgeted exactly by default.
    second = first.copy(gas_limit=first.gas_limit + gas_delta)
    target, body_frame = claim_body(pre, first)
    valid = gas_delta >= 0
    tx = Transaction(
        sender=sender,
        frames=[
            Frame.proof(sender),
            first,
            second,
            Frame.verify(),
            body_frame,
        ],
        error=None if valid else INVALID_EXECUTION,
    )
    expect_outcome(state_test, pre, fork, sender, target, tx, valid)


def test_secp256k1_claim_proved_by_two_signatures(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
) -> None:
    """
    Prove one claim in two proof frames holding different valid
    signatures of the same digest by the same key: both hold, and
    `HASCLAIM` finds the claim.
    """
    sender = pre.fund_eoa()
    signer = pre.fund_eoa(amount=0)
    first = Frame.proof(signer, msg=DIGEST)
    second = Frame.proof(
        signer, msg=DIGEST, proof=secp256k1_proof_with_nonce(signer, nonce=2)
    )
    assert first.proof_bytes != second.proof_bytes
    target, body_frame = claim_body(pre, first)
    tx = Transaction(
        sender=sender,
        frames=[
            Frame.proof(sender),
            first,
            second,
            Frame.verify(),
            body_frame,
        ],
    )
    expect_outcome(state_test, pre, fork, sender, target, tx, True)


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
    every other frame finds warm. Those sets hold the precompiles, so
    the verifier's call to one is charged as warm.
    """
    sender = pre.fund_eoa()
    target = body_target(pre)
    # Forwarding no gas keeps the budget exact: the precompile call fails
    # and the verifier ignores its result.
    code = Op.POP(Op.STATICCALL(gas=0, address=0x04, address_warm=True))
    verifier = accepting_verifier(pre, code + Op.STOP)
    proof = contract_proof(
        verifier,
        gas_limit=fork.gas_costs().COLD_ACCOUNT_ACCESS
        + code.gas_cost(fork)
        + gas_delta,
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


@pytest.mark.parametrize(
    "calls_precompile",
    [
        pytest.param(False, id="verifier_stops"),
        pytest.param(True, id="verifier_calls_precompile"),
    ],
)
def test_proof_frame_warms_nothing_for_later_frames(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    calls_precompile: bool,
) -> None:
    """
    Measure a body frame's access to a contract verifier as cold after a
    proof frame called it, also when the verifier made a call of its own
    to a precompile.
    """
    sender = pre.fund_eoa()
    if calls_precompile:
        # The claim fails unless the call succeeds, so a valid
        # transaction shows the verifier made it.
        verifier = accepting_verifier(
            pre,
            Conditional(
                condition=Op.STATICCALL(Op.GAS, 0x04, 0, 32, 0, 32),
                if_true=Op.STOP,
                if_false=Op.REVERT(0, 0),
            ),
        )
    else:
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


@pytest.mark.with_all_protocol_verifiers
def test_protocol_verifier_cold_after_its_proof_frame(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    protocol_verifier: Address,
) -> None:
    """
    Measure a body frame's access to a protocol verifier as cold after a
    proof frame evaluated it: the verifier is warm in the proof frame's
    own access sets only.
    """
    sender = pre.fund_eoa()
    access = Op.POP(Op.BALANCE(protocol_verifier, address_warm=False))
    probe_code = (
        Op.GAS
        + access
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
            digest_proof(pre, protocol_verifier),
            Frame.verify(),
            Frame.sender(target=probe),
        ],
    )
    # BALANCE's cold access, plus the PUSH20 and the second GAS.
    measured = (access + Op.GAS).execution_cost(fork)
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
    and `HASCLAIM` finds the claim under the sender as its verifier.
    """
    verifier_path = (
        Op.JUMPI(Op.ADD(Op.PC, 0), Op.CALLDATASIZE) + Op.JUMPDEST + Op.STOP
    )
    code = Conditional(
        condition=Op.CALLDATASIZE,
        if_true=Op.STOP,
        if_false=Conditional(
            condition=has_claim(Op.ADDRESS, bytes(Hash(1)), bytes(DIGEST)),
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
        pytest.param("delegated_to_identity", id="delegated_to_identity"),
    ],
)
@pytest.mark.exception_test
@pytest.mark.with_all_delegation_designations
def test_contract_verifier_without_code(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    verifier_kind: str,
) -> None:
    """
    Fail the claim of a proof frame whose verifier has no code — the
    default code reverts for a proof frame — or carries a delegation
    designation, which halts since that code can change.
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
        case "delegated_to_identity":
            proof = contract_proof(pre.fund_eoa(delegation=Address(0x04)))
        case _:
            raise ValueError(verifier_kind)
    tx = proving_tx(sender, target, [proof], error=INVALID_EXECUTION)
    expect_outcome(state_test, pre, fork, sender, target, tx, False)


@pytest.mark.exception_test
@pytest.mark.with_all_protocol_verifiers
@pytest.mark.with_all_delegation_designations
def test_verifier_delegated_to_protocol_verifier(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    protocol_verifier: Address,
) -> None:
    """
    Fail the claim of a proof frame whose verifier is an account
    delegated to a protocol verifier, with a proof that verifier accepts
    in a proof frame of its own: the delegation is not followed.
    """
    sender = pre.fund_eoa()
    target = body_target(pre)
    proof = digest_proof(pre, protocol_verifier, gas_limit=100_000)
    proof.target = pre.fund_eoa(delegation=protocol_verifier)
    tx = proving_tx(sender, target, [proof], error=INVALID_EXECUTION)
    expect_outcome(state_test, pre, fork, sender, target, tx, False)


class EchoSigner:
    """
    A signer whose signature of a message is the message itself, so the
    proof of a claim over a signature hash is that hash.
    """

    proof_verifier: Address | None = None

    def __init__(self, message_length: int) -> None:
        self.message_length = message_length
        self.signature_length = message_length

    def __bytes__(self) -> bytes:
        """Return the key of the claims this signer proves."""
        return bytes(Hash(1))

    def sign_message(self, message: bytes) -> Bytes:
        """Return `message`, of `message_length` bytes, as it is."""
        assert len(message) == self.message_length
        return Bytes(message)


@pytest.mark.parametrize(
    "msg",
    [
        pytest.param(bytes(32), id="sig_hash"),
        pytest.param(bytes(Spec.WIDE_SIG_HASH_LENGTH), id="wide_sig_hash"),
        pytest.param(bytes(DIGEST), id="digest"),
        pytest.param(bytes(WIDE_DIGEST), id="wide_digest"),
        pytest.param(bytes(39) + b"\x01", id="zero_40_bytes_but_last"),
        pytest.param(bytes(33), id="zero_33_bytes"),
        pytest.param(bytes(39), id="zero_39_bytes"),
        pytest.param(bytes(41), id="zero_41_bytes"),
        pytest.param(bytes(64), id="zero_64_bytes"),
    ],
)
def test_contract_verifier_calldata(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    msg: bytes,
) -> None:
    """
    Call a contract verifier with the claim `k || m || key || msg` and
    the proof after it, with no value, as the entry point. A zero `msg`
    of 32 or 40 bytes reaches the verifier as the signature hash of its
    length, and any other `msg` as it is.

    The proof is the `msg` the verifier should get, the signature hash
    itself where `msg` stands for one, and the verifier compares the two
    byte for byte.
    """
    sender = pre.fund_eoa()
    target = body_target(pre)
    claim = encode_claim(Hash(1), msg)
    proof_start = len(claim)
    msg_start = proof_start - len(msg)
    checks = [
        Op.EQ(Op.CALLDATASIZE, len(claim) + len(msg)),
        Op.EQ(
            Op.SHR(240, Op.CALLDATALOAD(0)), int.from_bytes(claim[:2], "big")
        ),
        Op.EQ(Op.CALLDATALOAD(Spec.CLAIM_LENGTHS_SIZE), 1),
        Op.ISZERO(Op.CALLVALUE),
        # The first and the last word of `msg` cover all of its bytes.
        Op.EQ(Op.CALLDATALOAD(msg_start), Op.CALLDATALOAD(proof_start)),
        Op.EQ(
            Op.CALLDATALOAD(proof_start - 32),
            Op.CALLDATALOAD(proof_start + len(msg) - 32),
        ),
    ]
    condition = checks[0]
    for check in checks[1:]:
        condition = Op.AND(condition, check)
    verifier = accepting_verifier(
        pre,
        Conditional(
            condition=condition, if_true=Op.STOP, if_false=Op.REVERT(0, 0)
        ),
    )
    if resolves_literally(msg):
        proof = contract_proof(verifier, proof=msg, msg=msg)
    else:
        proof = Frame.proof(
            EchoSigner(len(msg)), target=verifier, gas_limit=100_000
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


@pytest.mark.parametrize(
    "wrapped",
    [
        pytest.param("ecrecover", id="ecrecover"),
        pytest.param("p256verify", id="p256verify"),
    ],
)
@pytest.mark.parametrize(
    "signed",
    [
        pytest.param(DIGEST, id="valid_signature"),
        pytest.param(
            Hash(2),
            id="signature_of_another_digest",
            marks=pytest.mark.exception_test,
        ),
    ],
)
def test_contract_verifier_wrapping_signature_precompile(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    wrapped: str,
    signed: Hash,
) -> None:
    """
    Check a signature in a contract verifier with a `STATICCALL` to
    `ecrecover` or `P256VERIFY`, which the pure context admits: the
    claim holds only when the precompile confirms the signature of
    `msg` under `key`, and `HASCLAIM` finds it under the contract.
    """
    sender = pre.fund_eoa()
    # The wrapper reverts unless the precompile's result confirms the
    # claim, so the transaction is valid only if the call is admitted.
    if wrapped == "ecrecover":
        # Proof: `v (32 bytes, 27 or 28) || r || s`.
        signer = pre.fund_eoa(amount=0)
        signature = signer.sign_message(signed)
        proof_bytes = (27 + signature[0]).to_bytes(32, "big") + signature[1:]
        key = Hash(signer, left_padding=True)
        code: Bytecode = (
            Op.CALLDATACOPY(0, 34, 128)
            + Op.POP(
                Op.STATICCALL(
                    gas=Op.GAS,
                    address=EcrecoverSpec.ECRECOVER,
                    args_offset=0,
                    args_size=128,
                    ret_offset=128,
                    ret_size=32,
                )
            )
            + Conditional(
                condition=Op.EQ(Op.MLOAD(128), Op.CALLDATALOAD(2)),
                if_true=Op.STOP,
                if_false=Op.REVERT(0, 0),
            )
        )
    elif wrapped == "p256verify":
        # Proof: `r || s || qx || qy`, as the P-256 verifier takes it.
        proof_bytes = bytes(P256_SIGNER.sign_message(signed))
        key = Hash(p256_key(proof_bytes))
        code = (
            Op.CALLDATACOPY(0, 34, 160)
            + Op.POP(
                Op.STATICCALL(
                    gas=Op.GAS,
                    address=Spec7951.P256VERIFY,
                    args_offset=0,
                    args_size=160,
                    ret_offset=160,
                    ret_size=32,
                )
            )
            + Conditional(
                condition=Op.AND(
                    Op.EQ(Op.MLOAD(160), 1),
                    Op.EQ(
                        Op.AND(Op.SHA3(96, 64), 2**160 - 1),
                        Op.CALLDATALOAD(2),
                    ),
                ),
                if_true=Op.STOP,
                if_false=Op.REVERT(0, 0),
            )
        )
    else:
        raise ValueError(wrapped)
    wrapper = pre.deploy_contract(code=code)
    proof = Frame.proof(
        key=key,
        msg=DIGEST,
        proof=proof_bytes,
        target=wrapper,
        gas_limit=100_000,
    )
    target, body_frame = claim_body(pre, proof)
    valid = signed == DIGEST
    tx = Transaction(
        sender=sender,
        frames=[Frame.proof(sender), proof, Frame.verify(), body_frame],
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
    Op.HASCLAIM,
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
    # Read the `VERIFY` frame of `proving_tx`, frame 2, whose data other
    # frames may read: a proof frame's data halts every reader.
    if op == Op.FRAMEDATALOAD:
        return Op.POP(Op.FRAMEDATALOAD(offset=0, frame_index=2)) + Op.STOP
    if op == Op.FRAMEDATACOPY:
        return Op.FRAMEDATACOPY(0, 0, 0, 2) + Op.STOP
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
        pytest.param("bls12_g1add", True, id="failing_precompile"),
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
@pytest.mark.with_all_delegation_designations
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
        case "bls12_g1add":
            # `BLS12_G1ADD` rejects the call's empty input, so the call
            # fails.
            address = Address(0x0B)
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
@pytest.mark.with_all_protocol_verifiers
@pytest.mark.parametrize(
    "delegated",
    [
        pytest.param(False, id="protocol_verifier"),
        pytest.param(True, id="delegated_to_protocol_verifier"),
    ],
)
@pytest.mark.with_all_delegation_designations
def test_pure_context_staticcall_to_protocol_verifier(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    protocol_verifier: Address,
    delegated: bool,
) -> None:
    """
    Halt a contract verifier's `STATICCALL` to a protocol verifier, or
    to an account delegated to one, failing the claim: neither is an
    active precompile. The verifier ignores the call's result, so the
    claim fails only because the instruction itself halts.
    """
    sender = pre.fund_eoa()
    target = body_target(pre)
    callee = (
        pre.fund_eoa(amount=0, delegation=protocol_verifier)
        if delegated
        else protocol_verifier
    )
    code = Op.POP(Op.STATICCALL(gas=50_000, address=callee)) + Op.STOP
    verifier = accepting_verifier(pre, code)
    tx = proving_tx(
        sender,
        target,
        [contract_proof(verifier)],
        error=INVALID_EXECUTION,
    )
    expect_outcome(state_test, pre, fork, sender, target, tx, False)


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
    one. None of them reaches a protocol verifier either.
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


# --- The canonical signature hash -----------------------------------------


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
    proof_bytes: bytes,
) -> None:
    """
    Sign the canonical signature hash, which elides each proof to its
    length, test for the sender's claim over it, and price the proof by
    its length alone.

    The variants share one hash, so a relayer can swap a proof for
    another of the same length without changing it.
    """
    sender = pre.fund_eoa()
    verifier = accepting_verifier(pre)
    recorder_code = (
        Op.SSTORE(0, has_claim(Spec.SECP256K1_VERIFIER, sender)) + Op.STOP
    )
    recorder = pre.deploy_contract(code=recorder_code)

    def build(proof: bytes) -> Transaction:
        return Transaction(
            sender=sender,
            nonce=0,
            frames=[
                Frame.proof(sender),
                contract_proof(verifier, proof=proof),
                Frame.verify(),
                Frame.sender(target=recorder, code=recorder_code),
            ],
        )

    tx = build(proof_bytes).resolve_frames(fork)
    other = build(bytes(b ^ 0x5A for b in proof_bytes))
    sig_hash = tx.signature_hash
    other_sig_hash = other.signature_hash
    assert sig_hash == other_sig_hash

    state_test(
        pre=pre,
        tx=tx,
        post={
            recorder: Account(storage={0: 1}),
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
    elides its own proof but commits to its claim and length, and test
    for the claims of both signers.
    """
    sender = pre.fund_eoa()
    other = pre.fund_eoa(amount=0)
    recorder = pre.deploy_contract(
        code=Op.SSTORE(0, has_claim(Spec.SECP256K1_VERIFIER, sender))
        + Op.SSTORE(
            1,
            has_claim(
                Spec.SECP256K1_VERIFIER, other, None if msg_zero else DIGEST
            ),
        )
        + Op.STOP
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
        post={recorder: Account(storage={0: 1, 1: 1})},
    )


# --- Default code ----------------------------------------------------------


@pytest.mark.parametrize(
    "case,valid",
    [
        pytest.param("first_proof", True, id="first_proof"),
        pytest.param("second_proof", True, id="second_proof"),
        pytest.param("third_proof", True, id="third_proof"),
        pytest.param("duplicated_proof", True, id="duplicated_proof"),
        pytest.param(
            "no_scope",
            False,
            id="no_scope",
            marks=pytest.mark.exception_test,
        ),
        pytest.param(
            "frame_data",
            False,
            id="frame_data",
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
            "contract_verifier",
            False,
            id="contract_verifier",
            marks=pytest.mark.exception_test,
        ),
    ],
)
def test_default_code_claim(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    case: str,
    valid: bool,
) -> None:
    """
    Approve through the default code only when the `VERIFY` frame allows
    a scope and the transaction proves the claim of the secp256k1
    verifier for the frame's resolved target over the canonical
    signature hash, whichever proof frames prove it.
    """
    sender = pre.fund_eoa()
    target = body_target(pre)
    other = pre.fund_eoa(amount=0)
    proofs: List[Frame] = [Frame.proof(other), Frame.proof(sender)]
    reverting: List[Frame] = []
    match case:
        case "first_proof":
            proofs.reverse()
        case "second_proof":
            pass
        case "third_proof":
            proofs.insert(0, Frame.proof(pre.fund_eoa(amount=0)))
        case "duplicated_proof":
            proofs.insert(0, Frame.proof(sender))
        case "no_scope":
            # The claim is proven, so only the missing scope reverts the
            # frame ahead of the approving one.
            reverting = [Frame.verify(flags=Spec.APPROVE_NONE)]
        case "frame_data":
            reverting = [Frame.verify(data=b"\x00")]
        case "other_key":
            proofs = [Frame.proof(other)]
        case "explicit_msg":
            proofs = [Frame.proof(sender, msg=DIGEST)]
        case "p256_proof":
            proofs = [
                Frame.proof(
                    P256_SIGNER,
                    target=pre.deploy_contract(P256_CONTRACT_VERIFIER_CODE),
                )
            ]
        case "contract_verifier":
            proofs = [
                Frame.proof(
                    key=sender,
                    proof=b"",
                    target=accepting_verifier(pre),
                    gas_limit=100_000,
                )
            ]
        case _:
            raise ValueError(case)
    tx = Transaction(
        sender=sender,
        frames=[
            *proofs,
            *reverting,
            Frame.verify(),
            body(target),
        ],
        error=None if valid else INVALID_EXECUTION,
    )
    expect_outcome(state_test, pre, fork, sender, target, tx, valid)


@pytest.mark.exception_test
@pytest.mark.parametrize(
    "claim_in_frame_data",
    [
        pytest.param(False, id="no_claim"),
        pytest.param(True, id="claim_in_default_frame_data"),
    ],
)
def test_default_code_without_proofs(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    claim_in_frame_data: bool,
) -> None:
    """
    Refuse to approve through the default code when the transaction has
    no proof frame, even when a frame of another mode targets the
    secp256k1 verifier with the sender's claim as its data.
    """
    sender = pre.fund_eoa()
    target = body_target(pre)
    frames = [Frame.verify(), Frame.sender(target=target)]
    if claim_in_frame_data:
        # The sender's proof frame in all but its mode: it proves
        # nothing.
        frames.insert(
            0,
            Frame.default(
                target=Spec.SECP256K1_VERIFIER,
                data=encode_claim(Hash(sender, left_padding=True), bytes(32)),
            ),
        )
        frames.append(frames[0].copy(mode=Spec.MODE_SENDER))
    tx = Transaction(
        sender=sender,
        prove_sender=False,
        frames=frames,
        error=INVALID_EXECUTION,
    )
    expect_outcome(state_test, pre, fork, sender, target, tx, False)


DEFAULT_CODE_DATA_CASES = {
    "sender_null_target": [
        "empty",
        "zero_byte",
        "one_byte",
        "zero_word",
        "target_word",
        "two_words",
        "signature",
    ],
    "sender_explicit_target": ["empty", "zero_byte"],
    "sender_execution_scope": ["empty", "zero_byte"],
    "payer_payment_scope": ["empty", "zero_byte"],
}
"""
The data given to each default-code `VERIFY` frame: every shape of data
on the sender's plain frame, and one of them on the other frames.
"""


@pytest.mark.parametrize(
    "frame,data_case",
    [
        pytest.param(
            frame,
            data_case,
            id=f"{frame}-{data_case}",
            marks=[] if data_case == "empty" else pytest.mark.exception_test,
        )
        for frame, data_cases in DEFAULT_CODE_DATA_CASES.items()
        for data_case in data_cases
    ],
)
def test_default_code_frame_data(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    frame: str,
    data_case: str,
) -> None:
    """
    Revert the default code of a `VERIFY` frame carrying data, although
    the transaction proves the claim the frame's default code tests for:
    the default code takes no proof index, word or signature.

    The data is on one frame, the sender's with either target encoding
    or scope, or a sponsor's. Every case proves the claims of all its
    frames, and the same transaction with empty data is valid.
    """
    sender = pre.fund_eoa()
    payer = pre.fund_eoa()
    target = body_target(pre)
    sponsored = frame in ("sender_execution_scope", "payer_payment_scope")
    match data_case:
        case "empty":
            data = b""
        case "zero_byte":
            data = b"\x00"
        case "one_byte":
            data = b"\x01"
        case "zero_word":
            data = bytes(32)
        case "target_word":
            data = bytes(
                payer if frame == "payer_payment_scope" else sender
            ).rjust(32, b"\x00")
        case "two_words":
            data = bytes(64)
        case "signature":
            # A secp256k1 signature of the sender, `v || r || s`.
            data = bytes(sender.sign_message(DIGEST))
        case _:
            raise ValueError(data_case)
    execution_data, payment_data = (
        (b"", data) if frame == "payer_payment_scope" else (data, b"")
    )
    frames: List[Frame] = [Frame.proof(sender)]
    if sponsored:
        frames += [
            Frame.proof(payer),
            Frame.verify(flags=Spec.APPROVE_EXECUTION, data=execution_data),
            Frame.verify(
                flags=Spec.APPROVE_PAYMENT, target=payer, data=payment_data
            ),
        ]
    elif frame == "sender_explicit_target":
        frames.append(Frame.verify(target=sender, data=execution_data))
    elif frame == "sender_null_target":
        frames.append(Frame.verify(data=execution_data))
    else:
        raise ValueError(frame)
    valid = data_case == "empty"
    tx = Transaction(
        sender=sender,
        frames=[*frames, body(target)],
        error=None if valid else INVALID_EXECUTION,
    ).resolve_frames(fork, payer=payer if sponsored else sender)
    state_test(
        pre=pre,
        tx=tx,
        post={
            sender: Account(nonce=int(valid)),
            target: Account(storage={SLOT_EXECUTED: 1} if valid else {}),
        },
    )


@pytest.mark.exception_test
def test_default_code_of_p256_account(
    state_test: StateTestFiller,
    pre: Alloc,
) -> None:
    """
    Refuse to approve through the default code for a code-less sender
    whose address is that of a P-256 key, although the transaction
    proves the key's claim over the canonical signature hash under a
    P-256 contract verifier: the default code tests for a secp256k1
    claim only.
    """
    sender = Address(P256_SIGNER)
    pre.fund_address(sender, 10**18)
    target = body_target(pre)
    tx = Transaction(
        sender=sender,
        nonce=0,
        frames=[
            Frame.proof(
                P256_SIGNER,
                target=pre.deploy_contract(P256_CONTRACT_VERIFIER_CODE),
            ),
            Frame.verify(),
            Frame.sender(target=target),
        ],
        error=INVALID_EXECUTION,
    )
    state_test(
        pre=pre,
        tx=tx,
        post={
            sender: Account(nonce=0, balance=10**18),
            target: Account(storage={}),
        },
    )


@pytest.mark.parametrize(
    "gas_delta",
    [
        pytest.param(0, id="exact"),
        pytest.param(-1, id="one_short", marks=pytest.mark.exception_test),
    ],
)
def test_default_code_gas(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    gas_delta: int,
) -> None:
    """
    Budget the sender's default-code `VERIFY` frame exactly its entry
    access, in the transaction of the EIP's first example: the default
    code draws no execution gas of its own, so testing for the claim is
    free, and one gas less invalidates the transaction.
    """
    sender = pre.fund_eoa()
    target = body_target(pre)
    valid = gas_delta >= 0
    tx = Transaction(
        sender=sender,
        frames=[
            Frame.proof(sender),
            Frame.verify(gas_limit_delta=gas_delta),
            body(target),
        ],
        error=None if valid else INVALID_EXECUTION,
    )
    expect_outcome(state_test, pre, fork, sender, target, tx, valid)


# --- Introspection ---------------------------------------------------------


def test_frameparam_of_proof_frames(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
) -> None:
    """
    Read a proof frame's fields with `FRAMEPARAM`, for a contract
    verifier and a protocol verifier: its full data length, its mode and
    flags, its success, and its full budget as gas used.
    """
    sender = pre.fund_eoa()
    verifier = accepting_verifier(pre)
    proof = contract_proof(verifier, proof=b"\x01" * 10, gas_limit=50_000)
    params = {
        Spec.FRAMEPARAM_RESOLVED_TARGET: verifier,
        Spec.FRAMEPARAM_EXECUTION_GAS_LIMIT: 50_000,
        Spec.FRAMEPARAM_MODE: int(Spec.MODE_PROOF),
        # A proof frame sets no flags, so the slot is pre-set to a
        # sentinel that only the read clears.
        Spec.FRAMEPARAM_FLAGS: 0,
        Spec.FRAMEPARAM_DATA_LENGTH: Spec.MIN_CLAIM_LENGTH + 10,
        Spec.FRAMEPARAM_STATUS: int(Spec.STATUS_SUCCESS),
        Spec.FRAMEPARAM_STATE_GAS_LIMIT: 0,
        Spec.FRAMEPARAM_EXECUTION_GAS_USED: 50_000,
        Spec.FRAMEPARAM_STATE_GAS_USED: 0,
    }
    # The sender's own proof frame, which a protocol verifier evaluates.
    sender_proof = Frame.proof(sender)
    sender_proof_slots = 0x100
    sender_proof_params = {
        Spec.FRAMEPARAM_RESOLVED_TARGET: Spec.SECP256K1_VERIFIER,
        Spec.FRAMEPARAM_EXECUTION_GAS_LIMIT: sender_proof.gas_limit,
        Spec.FRAMEPARAM_MODE: int(Spec.MODE_PROOF),
        Spec.FRAMEPARAM_DATA_LENGTH: (
            Spec.MIN_CLAIM_LENGTH + sender.signature_length
        ),
        Spec.FRAMEPARAM_STATUS: int(Spec.STATUS_SUCCESS),
        Spec.FRAMEPARAM_EXECUTION_GAS_USED: sender_proof.gas_limit,
    }
    code = Bytecode()
    for param in params:
        code += Op.SSTORE(param, Op.FRAMEPARAM(1, param))
    for param in sender_proof_params:
        code += Op.SSTORE(sender_proof_slots + param, Op.FRAMEPARAM(0, param))
    recorder = pre.deploy_contract(
        code=code + Op.STOP, storage={Spec.FRAMEPARAM_FLAGS: 0xFF}
    )
    tx = Transaction(
        sender=sender,
        frames=[
            sender_proof,
            proof,
            Frame.verify(),
            Frame.sender(target=recorder, **RECORDER_BUDGET),
        ],
    )
    storage: Dict[int, object] = dict(params)
    for param, value in sender_proof_params.items():
        storage[sender_proof_slots + param] = value
    state_test(
        pre=pre,
        tx=tx,
        post={recorder: Account(storage=storage)},
    )


def readable_sender(pre: Alloc, read: Bytecode) -> Address:
    """
    Deploy a contract sender whose `VERIFY` code runs `read`, then
    approves execution and payment.
    """
    return pre.deploy_contract(code=Op.POP(read) + APPROVE_ALL, balance=10**18)


@pytest.mark.exception_test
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
def test_verify_frame_cannot_read_proof(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    read: str,
) -> None:
    """
    Halt a `VERIFY` frame reading a proof frame's data, even with a
    zero-length copy, invalidating the transaction: only its verifier
    receives the proof. The account approves when a read returns the
    encoded data, so a read that does not halt validates the transaction.
    """
    proof_word = 0x5A
    key_start = Spec.CLAIM_LENGTHS_SIZE
    msg_start = key_start + 32
    proof_start = Spec.MIN_CLAIM_LENGTH
    data_length = proof_start + 1
    match read:
        case "load_key":
            check: Bytecode = Op.JUMPI(
                0x40,
                Op.EQ(Op.FRAMEDATALOAD(offset=key_start, frame_index=0), 1),
            )
        case "load_proof":
            check = Op.JUMPI(
                0x40,
                Op.EQ(
                    Op.FRAMEDATALOAD(offset=proof_start, frame_index=0),
                    proof_word << 248,
                ),
            )
        case "load_msg":
            check = Op.JUMPI(
                0x40,
                Op.ISZERO(Op.FRAMEDATALOAD(offset=msg_start, frame_index=0)),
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
            check = Op.FRAMEDATACOPY(0, key_start, 32, 0) + Op.JUMPI(
                0x40, Op.EQ(Op.MLOAD(0), 1)
            )
        case "copy_past_end":
            check = (
                Op.MSTORE(0, Op.NOT(0))
                + Op.FRAMEDATACOPY(0, data_length - 1, 32, 0)
                + Op.JUMPI(0x40, Op.EQ(Op.MLOAD(0), proof_word << 248))
            )
        case "copy_proof":
            check = Op.FRAMEDATACOPY(0, proof_start, 1, 0) + Op.JUMPI(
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
            ),
            Frame.verify(pin_gas=False),
            body(target),
        ],
        error=INVALID_EXECUTION,
    )
    post = {target: Account(storage={})}
    tx = tx.resolve_frames(fork, pin_total_gas=False)
    state_test(pre=pre, tx=tx, post=post)


@pytest.mark.exception_test
def test_verify_frame_cannot_read_proof_in_nested_call(
    state_test: StateTestFiller,
    pre: Alloc,
) -> None:
    """
    Halt a contract that a `VERIFY` frame calls when it reads a proof
    frame's data: the rule follows the executing transaction frame, not
    the call depth. The call fails and the account refuses to approve.
    """
    proof_word = 0x5A
    reader = pre.deploy_contract(
        code=Op.MSTORE(
            0,
            Op.FRAMEDATALOAD(offset=Spec.MIN_CLAIM_LENGTH, frame_index=0),
        )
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
            ),
            Frame.verify(),
            Frame.sender(target=target),
        ],
        error=INVALID_EXECUTION,
    )
    post = {target: Account(storage={})}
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
        pytest.param("copy_empty", id="framedatacopy_zero_length"),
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
    Halt a non-`VERIFY` frame reading a proof frame's data, even with a
    zero-length copy; the frame fails alone, forfeiting its budget.
    """
    sender = pre.fund_eoa()
    match opcode:
        case "load":
            read: Bytecode = Op.POP(Op.FRAMEDATALOAD(offset=0, frame_index=1))
        case "copy":
            read = Op.FRAMEDATACOPY(0, 0, 32, 1)
        case "copy_empty":
            read = Op.FRAMEDATACOPY(0, 0, 0, 1)
        case _:
            raise ValueError(opcode)
    reader = pre.deploy_contract(code=read + Op.SSTORE(0, 1) + Op.STOP)
    body = (
        Frame.sender(target=reader, outcome=FrameOutcome.HALT)
        if mode == "sender"
        else Frame.default(target=reader, outcome=FrameOutcome.HALT)
    )
    tx = Transaction(
        sender=sender,
        frames=[
            Frame.proof(sender),
            contract_proof(accepting_verifier(pre)),
            Frame.verify(),
            body,
        ],
    ).resolve_frames(fork)
    state_test(
        pre=pre,
        tx=tx,
        post={sender: Account(nonce=1), reader: Account(storage={})},
    )


@pytest.mark.with_all_call_opcodes
@pytest.mark.parametrize(
    "mode",
    [pytest.param("sender", id="sender"), pytest.param("default")],
)
def test_non_verify_frame_cannot_read_proof_in_nested_call(
    state_test: StateTestFiller,
    pre: Alloc,
    call_opcode: Op,
    mode: str,
) -> None:
    """
    Halt a contract that a non-`VERIFY` frame calls when it reads a
    proof frame's data: the call fails alone and the frame carries on.
    """
    sender = pre.fund_eoa()
    reader = pre.deploy_contract(
        code=Op.POP(Op.FRAMEDATALOAD(offset=0, frame_index=1)) + Op.STOP
    )
    caller = pre.deploy_contract(
        code=Op.SSTORE(0, Op.ISZERO(call_opcode(gas=10_000, address=reader)))
        + Op.STOP
    )
    body = (
        Frame.sender(target=caller)
        if mode == "sender"
        else Frame.default(target=caller)
    )
    tx = Transaction(
        sender=sender,
        frames=[
            Frame.proof(sender),
            contract_proof(accepting_verifier(pre)),
            Frame.verify(),
            body,
        ],
    )
    state_test(
        pre=pre,
        tx=tx,
        post={sender: Account(nonce=1), caller: Account(storage={0: 1})},
    )


# --- Charging and receipts -------------------------------------------------


def test_receipts_of_several_proof_frames(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
) -> None:
    """
    Prove claims with every protocol verifier and a contract verifier,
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
            gas_limit=PROTOCOL_VERIFIER_ENTRY_GAS
            + Spec.SECP256K1_VERIFIER_GAS
            + surplus,
        ),
        leansphincs_proof(
            gas_limit=PROTOCOL_VERIFIER_ENTRY_GAS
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


@pytest.mark.with_all_protocol_verifiers
@pytest.mark.parametrize(
    "called",
    [
        pytest.param(False, id="evaluated_only"),
        pytest.param(True, id="then_called"),
    ],
)
def test_protocol_verifier_in_several_transactions(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
    fork: Fork,
    protocol_verifier: Address,
    called: bool,
) -> None:
    """
    Evaluate one protocol verifier in the proof frames of two
    transactions of a block, at the same cost each time and without an
    entry in the block access list; a later transaction's `CALL` to the
    verifier halts and adds the entry.
    """
    post: Dict[Address, Account] = {}
    txs: List[Transaction] = []
    for _ in range(2):
        sender = pre.fund_eoa()
        target = body_target(pre)
        tx = proving_tx(
            sender,
            target,
            [digest_proof(pre, protocol_verifier)],
        ).resolve_frames(fork, pin_total_gas=False)
        txs.append(tx)
        post[sender] = Account(
            nonce=1,
            balance_change=-GasFee(
                tx, gas=tx.frame_settlement(fork).payer_gas_used()
            ),
        )
        post[target] = Account(storage={SLOT_EXECUTED: 1})
    if called:
        caller = pre.deploy_contract(
            code=Op.SSTORE(
                0, Op.ISZERO(Op.CALL(gas=10_000, address=protocol_verifier))
            )
            + Op.STOP
        )
        txs.append(Transaction(sender=pre.fund_eoa(), to=caller))
        post[caller] = Account(storage={0: 1})
    blockchain_test(
        pre=pre,
        blocks=[
            Block(
                txs=txs,
                expected_block_access_list=BlockAccessListExpectation(
                    account_expectations={
                        # `None` asserts absence.
                        protocol_verifier: (
                            BalAccountExpectation.empty() if called else None
                        ),
                    },
                ),
            )
        ],
        post=post,
    )


def curve_point_after(prefix: bytes) -> bytes:
    """
    Return `x || y`, each a word, of the first point of the `ecAdd` curve
    whose `x` starts with `prefix`.
    """
    start = int.from_bytes(prefix.ljust(32, b"\x00"), "big")
    for x in range(start + 1, start + 2**16):
        y_squared = (x**3 + 3) % Spec196.P
        y = pow(y_squared, (Spec196.P + 1) // 4, Spec196.P)
        if y * y % Spec196.P == y_squared:
            return x.to_bytes(32, "big") + y.to_bytes(32, "big")
    raise AssertionError("no point found")


PRECOMPILE_INPUT_POINT = curve_point_after(
    bytes([Spec.MIN_CLAIM_FIELD_LENGTH] * Spec.CLAIM_LENGTHS_SIZE)
)
"""
A point of the `ecAdd` curve whose `x` starts with the length bytes of a
claim of a 32-byte key and `msg`.
"""

PRECOMPILE_INPUT_KEY = Hash(PRECOMPILE_INPUT_POINT[2:34])
PRECOMPILE_INPUT_MSG = Hash(PRECOMPILE_INPUT_POINT[34:] + bytes(2))
PRECOMPILE_INPUT_PROOF = bytes(192 - 2 - 32 - 32)
"""
Proof that, after `PRECOMPILE_INPUT_KEY` and `PRECOMPILE_INPUT_MSG`,
makes an input many precompiles succeed on: `ecAdd` adds the point at
infinity to `PRECOMPILE_INPUT_POINT`, `ecMul` multiplies it by zero,
`ecPairing` pairs it with the point at infinity, and others succeed
whatever they are given. The length bytes leading every claim make
`MODEXP` read lengths and `BLAKE2F` rounds too large for any input.
"""


@pytest.mark.exception_test
@pytest.mark.with_all_precompiles
@with_code_at_precompile
def test_other_precompile_as_verifier(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    precompile: Address,
    precompile_code: CodeAt,
) -> None:
    """
    Fail the claim of a proof frame whose verifier is an active
    precompile: the frame halts whether or not the precompile would
    succeed, since no precompile takes `key || msg || proof` and some
    succeed on any input. Code at the precompile's address, which
    would succeed, does not run.
    """
    place_code_at(pre, precompile, precompile_code, code=Op.STOP)
    sender = pre.fund_eoa()
    target = body_target(pre)
    proof = Frame.proof(
        key=PRECOMPILE_INPUT_KEY,
        msg=PRECOMPILE_INPUT_MSG,
        proof=PRECOMPILE_INPUT_PROOF,
        target=precompile,
        gas_limit=1_000_000,
    )
    tx = proving_tx(sender, target, [proof], error=INVALID_EXECUTION)
    expect_outcome(state_test, pre, fork, sender, target, tx, False)
