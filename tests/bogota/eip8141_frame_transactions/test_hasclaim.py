"""
Tests for the `HASCLAIM` instruction of
[EIP-8141: Frame Transaction](https://eips.ethereum.org/EIPS/eip-8141).

`HASCLAIM(verifier, key, msg)` pushes 1 when some proof frame of the
transaction proves exactly that claim, and 0 otherwise. Most tests have a
contract store the result over a sentinel, so a 0 is told apart from an
instruction that never ran.
"""

from typing import Dict, List

import pytest
from execution_testing import (
    Account,
    Address,
    Alloc,
    Bytecode,
    Conditional,
    Fork,
    Frame,
    FrameOutcome,
    Hash,
    Op,
    Opcode,
    StateTestFiller,
    Storage,
    Transaction,
    compute_create_address,
)
from execution_testing import Macros as Om

from .helpers import APPROVE_ALL
from .proof_helpers import DIGEST, LEANSPHINCS_KEY
from .spec import Spec, ref_spec_8141

REFERENCE_SPEC_GIT_PATH = ref_spec_8141.git_path
REFERENCE_SPEC_VERSION = ref_spec_8141.version

pytestmark = pytest.mark.valid_from("Bogota")

SENTINEL = 0xBA5E
"""Value a result slot holds until the instruction's result is stored."""

KEY = Hash(0xC1A1)
"""Key of the claims proven under a contract verifier."""

FUNDS = 10**18
"""Balance of a contract sender: far above any `max_cost` here."""

CONTRACT_VERIFIER_GAS = 20_000
"""Execution budget of a contract verifier's proof frame."""

FRAME_GAS = 400_000
"""Execution budget of a frame whose code creates a contract."""

SIG_HASH = Op.TXPARAM(Spec.TXPARAM_SIG_HASH)
"""Push the canonical signature hash."""


def contract_claim(
    verifier: Address | None,
    key: Hash = KEY,
    msg: Hash | None = DIGEST,
    proof: bytes = b"",
) -> Frame:
    """
    Return a proof frame claiming `(verifier, key, msg)` under a contract
    verifier, the canonical signature hash standing in for an unset
    `msg`.
    """
    return Frame.proof(
        key=key,
        msg=msg,
        proof=proof,
        target=verifier,
        gas_limit=CONTRACT_VERIFIER_GAS,
    )


def explicit_claim(verifier: Address, key: Hash = KEY) -> Bytecode:
    """Return code testing for the claim `(verifier, key, DIGEST)`."""
    return Op.HASCLAIM(verifier, key, DIGEST)


@pytest.mark.parametrize(
    "verifier,key,msg,proven",
    [
        # The sender's secp256k1 claim over the canonical signature hash.
        pytest.param("secp256k1", "sender", "sig_hash", True),
        pytest.param("secp256k1", "sender", "zero", False),
        pytest.param("secp256k1", "sender", "sig_hash_other_bit", False),
        pytest.param("secp256k1", "sender_other_bit", "sig_hash", False),
        pytest.param("secp256k1", "sender_bit_160", "sig_hash", False),
        pytest.param("secp256k1_other_bit", "sender", "sig_hash", False),
        pytest.param("secp256k1_bit_160", "sender", "sig_hash", False),
        pytest.param("secp256k1_bit_255", "sender", "sig_hash", False),
        # A claim over an explicit digest under a contract verifier.
        pytest.param("contract", "key", "digest", True),
        pytest.param("contract", "key", "digest_other_bit", False),
        pytest.param("contract", "key", "zero", False),
        pytest.param("contract", "key", "sig_hash", False),
        pytest.param("key", "contract", "digest", False),
        pytest.param("contract", "digest", "key", False),
        pytest.param("digest", "key", "contract", False),
        # The parts of two claims do not combine.
        pytest.param("contract", "sender", "sig_hash", False),
        pytest.param("secp256k1", "key", "digest", False),
        # An account's claim over the canonical signature hash that only
        # a contract verifier accepted.
        pytest.param("contract", "other", "sig_hash", True),
        pytest.param("secp256k1", "other", "sig_hash", False),
    ],
)
def test_hasclaim_operands(
    state_test: StateTestFiller,
    pre: Alloc,
    verifier: str,
    key: str,
    msg: str,
    proven: bool,
) -> None:
    """
    Test for a claim with each operand exact, altered and misplaced:
    only the three words of one proof frame's claim, in the order
    verifier, key, `msg`, give 1.

    The words are compared whole, a zero `msg` operand is the digest
    zero, and a claim is found under the verifier that accepted it and
    no other.
    """
    sender = pre.fund_eoa()
    other = pre.fund_eoa(amount=0)
    contract_verifier = pre.deploy_contract(code=Op.STOP)
    secp256k1 = int.from_bytes(Spec.SECP256K1_VERIFIER, "big")
    sender_word = int.from_bytes(sender, "big")
    digest = int.from_bytes(DIGEST, "big")
    words: Dict[str, int | Bytecode] = {
        "secp256k1": secp256k1,
        "secp256k1_other_bit": secp256k1 ^ 1,
        "secp256k1_bit_160": secp256k1 | 1 << 160,
        "secp256k1_bit_255": secp256k1 | 1 << 255,
        "contract": int.from_bytes(contract_verifier, "big"),
        "sender": sender_word,
        "sender_other_bit": sender_word ^ 1,
        "sender_bit_160": sender_word | 1 << 160,
        "other": int.from_bytes(other, "big"),
        "key": int.from_bytes(KEY, "big"),
        "sig_hash": SIG_HASH,
        "sig_hash_other_bit": Op.XOR(SIG_HASH, 1),
        "digest": digest,
        "digest_other_bit": digest ^ 1,
        "zero": 0,
    }
    recorder = pre.deploy_contract(
        code=Op.SSTORE(0, Op.HASCLAIM(words[verifier], words[key], words[msg]))
        + Op.STOP,
        storage={0: SENTINEL},
    )
    tx = Transaction(
        sender=sender,
        frames=[
            Frame.proof(sender),
            contract_claim(contract_verifier),
            contract_claim(
                contract_verifier,
                key=Hash(bytes(other), left_padding=True),
                msg=None,
            ),
            Frame.verify(),
            Frame.sender(target=recorder),
        ],
    )
    state_test(
        pre=pre,
        tx=tx,
        post={recorder: Account(storage={0: int(proven)})},
    )


def test_hasclaim_leansphincs_key(
    state_test: StateTestFiller,
    pre: Alloc,
) -> None:
    """
    Test for a leanSPHINCS claim under the words its key could be taken
    for: the claim is under the hash of the public key, and under neither
    the public key's first bytes nor the address the hash gives.
    """
    sender = pre.fund_eoa()
    key = bytes(LEANSPHINCS_KEY)
    storage = Storage()
    code = (
        Op.SSTORE(
            storage.store_next(1, "hash"),
            explicit_claim(Spec.LEANSPHINCS_VERIFIER, Hash(key)),
        )
        + Op.SSTORE(
            storage.store_next(0, "public_key_start"),
            explicit_claim(
                Spec.LEANSPHINCS_VERIFIER,
                Hash(LEANSPHINCS_KEY.public_key[:32]),
            ),
        )
        + Op.SSTORE(
            storage.store_next(0, "address"),
            explicit_claim(
                Spec.LEANSPHINCS_VERIFIER,
                Hash(key[12:], left_padding=True),
            ),
        )
        + Op.STOP
    )
    recorder = pre.deploy_contract(
        code=code, storage=dict.fromkeys(storage, SENTINEL)
    )
    tx = Transaction(
        sender=sender,
        frames=[
            Frame.proof(sender),
            Frame.proof(LEANSPHINCS_KEY, msg=DIGEST),
            Frame.verify(),
            Frame.sender(target=recorder),
        ],
    )
    state_test(pre=pre, tx=tx, post={recorder: Account(storage=storage)})


def test_hasclaim_without_proof_frames(
    state_test: StateTestFiller,
    pre: Alloc,
) -> None:
    """
    Test for claims in a transaction without proof frames: the
    instruction pushes 0 and does not halt.
    """
    sender = pre.deploy_contract(code=APPROVE_ALL, balance=FUNDS)
    contract_verifier = pre.deploy_contract(code=Op.STOP)
    storage = Storage()
    code = (
        Op.SSTORE(
            storage.store_next(0, "explicit_claim"),
            explicit_claim(contract_verifier),
        )
        + Op.SSTORE(
            storage.store_next(0, "sender_claim"),
            Op.HASCLAIM(Spec.SECP256K1_VERIFIER, sender, SIG_HASH),
        )
        + Op.SSTORE(storage.store_next(0, "zero_words"), Op.HASCLAIM(0, 0, 0))
        + Op.STOP
    )
    recorder = pre.deploy_contract(code=code, storage=storage.canary())
    tx = Transaction(
        sender=sender,
        nonce=1,
        frames=[Frame.verify(), Frame.sender(target=recorder)],
    )
    state_test(pre=pre, tx=tx, post={recorder: Account(storage=storage)})


@pytest.mark.parametrize(
    "gas_delta,outcome",
    [
        pytest.param(0, FrameOutcome.SUCCESS, id="exact"),
        pytest.param(-1, FrameOutcome.HALT, id="one_short"),
    ],
)
def test_hasclaim_gas(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    gas_delta: int,
    outcome: FrameOutcome,
) -> None:
    """
    Budget a frame exactly for one `HASCLAIM`, and one gas less, in a
    transaction with several proof frames: the instruction has a fixed
    cost, whatever the number of claims it is tested against.
    """
    sender = pre.fund_eoa()
    verifiers = [pre.deploy_contract(code=Op.STOP) for _ in range(3)]
    code = explicit_claim(verifiers[-1])
    probe = pre.deploy_contract(code=code)
    tx = Transaction(
        sender=sender,
        frames=[
            Frame.proof(sender),
            *[contract_claim(verifier) for verifier in verifiers],
            Frame.verify(),
            # The operands are pushed first, so one gas short the frame
            # runs out at the instruction itself.
            Frame.sender(
                target=probe,
                code=code,
                gas_limit_delta=gas_delta,
                outcome=outcome,
            ),
        ],
    ).resolve_frames(fork)
    state_test(pre=pre, tx=tx, post={sender: Account(nonce=1)})


@pytest.mark.parametrize(
    "operands,outcome",
    [
        pytest.param(3, FrameOutcome.SUCCESS, id="three_operands"),
        pytest.param(2, FrameOutcome.HALT, id="two_operands"),
    ],
)
def test_hasclaim_stack(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    operands: int,
    outcome: FrameOutcome,
) -> None:
    """
    Run `HASCLAIM` over a stack of three operands above two other words,
    and over a stack of two words: it pops three words and pushes one,
    and halts on fewer than three.
    """
    sender = pre.fund_eoa()
    contract_verifier = pre.deploy_contract(code=Op.STOP)
    storage = Storage()
    if operands == 3:
        # The result is on top, with both lower words still under it.
        code = (
            Op.PUSH2(0xB0B0)
            + Op.PUSH2(0xA0A0)
            + explicit_claim(contract_verifier)
            + Op.PUSH1(storage.store_next(1, "result"))
            + Op.SSTORE
            + Op.PUSH1(storage.store_next(0xA0A0, "word_under_operands"))
            + Op.SSTORE
            + Op.PUSH1(storage.store_next(0xB0B0, "lowest_word"))
            + Op.SSTORE
            + Op.STOP
        )
    elif operands == 2:
        code = (
            Op.PUSH32(KEY) + Op.PUSH20(contract_verifier) + Op.HASCLAIM
        ) + Op.STOP
    else:
        raise ValueError(operands)
    probe = pre.deploy_contract(code=code)
    tx = Transaction(
        sender=sender,
        frames=[
            Frame.proof(sender),
            contract_claim(contract_verifier),
            Frame.verify(),
            Frame.sender(
                target=probe,
                outcome=outcome,
                pin_gas=outcome is FrameOutcome.HALT,
                state_gas_used=code.state_cost(fork),
            ),
        ],
    ).resolve_frames(fork)
    state_test(pre=pre, tx=tx, post={probe: Account(storage=storage)})


def claim_context_test(
    state_test: StateTestFiller,
    pre: Alloc,
    mode: int,
    verifier: Address,
    result: Bytecode,
) -> None:
    """
    Fill a transaction proving `(verifier, KEY, DIGEST)` in which code of
    a frame of `mode` leaves `result` on its stack: a `DEFAULT` or
    `SENDER` frame's target stores it, and a contract sender's `VERIFY`
    frame approves only if it is 1.
    """
    proof = contract_claim(verifier)
    if mode in (Spec.MODE_DEFAULT, Spec.MODE_SENDER):
        sender = pre.fund_eoa()
        recorder = pre.deploy_contract(
            code=Op.SSTORE(0, result) + Op.STOP, storage={0: SENTINEL}
        )
        tx = Transaction(
            sender=sender,
            frames=[
                Frame.proof(sender),
                proof,
                Frame.verify(),
                Frame(mode=mode, target=recorder),
            ],
        )
        post = {recorder: Account(storage={0: 1})}
    elif mode == Spec.MODE_VERIFY:
        account = pre.deploy_contract(
            code=Conditional(
                condition=result,
                if_true=APPROVE_ALL,
                if_false=Op.REVERT(0, 0),
            ),
            balance=FUNDS,
        )
        tx = Transaction(
            sender=account,
            nonce=1,
            frames=[proof, Frame.verify()],
        )
        post = {account: Account(nonce=2)}
    else:
        raise ValueError(mode)
    state_test(pre=pre, tx=tx, post=post)


FRAME_MODES = [
    pytest.param(Spec.MODE_DEFAULT, id="default_frame"),
    pytest.param(Spec.MODE_VERIFY, id="verify_frame"),
    pytest.param(Spec.MODE_SENDER, id="sender_frame"),
]
"""The modes of the frames whose code can run `HASCLAIM`."""


@pytest.mark.parametrize("mode", FRAME_MODES)
def test_hasclaim_in_frame_modes(
    state_test: StateTestFiller,
    pre: Alloc,
    mode: int,
) -> None:
    """
    Find a proven claim from the code a frame of each mode enters.
    """
    verifier = pre.deploy_contract(code=Op.STOP)
    claim_context_test(
        state_test, pre, mode, verifier, explicit_claim(verifier)
    )


@pytest.mark.with_all_call_opcodes
@pytest.mark.parametrize("mode", FRAME_MODES)
def test_hasclaim_in_nested_call(
    state_test: StateTestFiller,
    pre: Alloc,
    mode: int,
    call_opcode: Opcode,
) -> None:
    """
    Find a proven claim from code a frame reaches through each call
    instruction: the claims belong to the transaction, not to the
    frame's top-level call.
    """
    verifier = pre.deploy_contract(code=Op.STOP)
    library = pre.deploy_contract(
        code=Op.MSTORE(0, explicit_claim(verifier)) + Op.RETURN(0, 32)
    )
    result = Op.POP(
        call_opcode(gas=Op.GAS, address=library, ret_offset=0, ret_size=32)
    ) + Op.MLOAD(0)
    claim_context_test(state_test, pre, mode, verifier, result)


@pytest.mark.with_all_create_opcodes
def test_hasclaim_in_initcode(
    state_test: StateTestFiller,
    pre: Alloc,
    create_opcode: Op,
) -> None:
    """
    Find a proven claim from the initcode of a contract a frame creates.
    """
    sender = pre.fund_eoa()
    verifier = pre.deploy_contract(code=Op.STOP)
    initcode = Op.SSTORE(0, explicit_claim(verifier)) + Op.STOP
    factory = pre.deploy_contract(
        code=Om.MSTORE(bytes(initcode), 0)
        + Op.POP(create_opcode(value=0, offset=0, size=len(initcode)))
        + Op.STOP
    )
    created = compute_create_address(
        address=factory, nonce=1, initcode=initcode, opcode=create_opcode
    )
    tx = Transaction(
        sender=sender,
        frames=[
            Frame.proof(sender),
            contract_claim(verifier),
            Frame.verify(),
            Frame.sender(target=factory, gas_limit=FRAME_GAS),
        ],
    )
    state_test(pre=pre, tx=tx, post={created: Account(storage={0: 1})})


@pytest.mark.parametrize(
    "arrangement",
    [
        "first_then_second",
        "second_then_first",
        "first_proven_twice",
        "first_proven_by_two_proofs",
        "other_proofs",
    ],
)
def test_hasclaim_claim_set(
    state_test: StateTestFiller,
    pre: Alloc,
    arrangement: str,
) -> None:
    """
    Prove the same two claims with the proof frames in either order,
    with one claim proven twice, and with other proofs: `HASCLAIM`
    depends on the set of claims only, so every arrangement gives the
    same results.
    """
    sender = pre.fund_eoa()
    verifier = pre.deploy_contract(code=Op.STOP)
    first_key, second_key, unproven_key = Hash(0xA1), Hash(0xA2), Hash(0xA3)
    first = contract_claim(verifier, key=first_key)
    second = contract_claim(verifier, key=second_key)
    proofs: List[Frame]
    match arrangement:
        case "first_then_second":
            proofs = [first, second]
        case "second_then_first":
            proofs = [second, first]
        case "first_proven_twice":
            proofs = [first, second, first.copy()]
        case "first_proven_by_two_proofs":
            proofs = [
                first,
                contract_claim(verifier, key=first_key, proof=b"\x01"),
                second,
            ]
        case "other_proofs":
            proofs = [
                contract_claim(verifier, key=first_key, proof=b"\x01"),
                contract_claim(verifier, key=second_key, proof=b"\x02"),
            ]
        case _:
            raise ValueError(arrangement)
    storage = Storage()
    code = (
        Op.SSTORE(
            storage.store_next(1, "first"),
            explicit_claim(verifier, first_key),
        )
        + Op.SSTORE(
            storage.store_next(1, "second"),
            explicit_claim(verifier, second_key),
        )
        + Op.SSTORE(
            storage.store_next(0, "unproven"),
            explicit_claim(verifier, unproven_key),
        )
        + Op.STOP
    )
    recorder = pre.deploy_contract(
        code=code, storage=dict.fromkeys(storage, SENTINEL)
    )
    tx = Transaction(
        sender=sender,
        frames=[
            Frame.proof(sender),
            *proofs,
            Frame.verify(),
            Frame.sender(target=recorder),
        ],
    )
    state_test(pre=pre, tx=tx, post={recorder: Account(storage=storage)})


@pytest.mark.parametrize(
    "failure",
    ["reverted_frame", "unrolled_batch", "reverted_inner_call"],
)
def test_hasclaim_after_reverted_execution(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    failure: str,
) -> None:
    """
    Find a proven claim after execution that also tested for it was
    discarded, by a reverted frame, an unrolled atomic batch or a
    reverted inner call: the claims are fixed once the proof frames have
    run, and no revert restores them.
    """
    sender = pre.fund_eoa()
    verifier = pre.deploy_contract(code=Op.STOP)
    reverter_code = Op.POP(explicit_claim(verifier)) + Op.REVERT(0, 0)
    reverter = pre.deploy_contract(code=reverter_code)
    record = Op.SSTORE(0, explicit_claim(verifier))
    if failure == "reverted_inner_call":
        record = Op.POP(Op.CALL(gas=Op.GAS, address=reverter)) + record
    recorder = pre.deploy_contract(
        code=record + Op.STOP, storage={0: SENTINEL}
    )
    reverting = Frame.sender(
        target=reverter, code=reverter_code, outcome=FrameOutcome.REVERT
    )
    recording = Frame.sender(target=recorder, pin_gas=False)
    frames: List[Frame]
    match failure:
        case "reverted_frame":
            frames = [reverting, recording]
        case "unrolled_batch":
            frames = [
                Frame.sender(
                    flags=Spec.ATOMIC_BATCH_FLAG,
                    target=recorder,
                    pin_gas=False,
                    outcome=FrameOutcome.UNROLLED,
                ),
                reverting,
                recording,
            ]
        case "reverted_inner_call":
            frames = [recording]
        case _:
            raise ValueError(failure)
    tx = Transaction(
        sender=sender,
        frames=[
            Frame.proof(sender),
            contract_claim(verifier),
            Frame.verify(),
            *frames,
        ],
    ).resolve_frames(fork)
    state_test(
        pre=pre,
        tx=tx,
        post={recorder: Account(storage={0: 1})},
    )


def test_hasclaim_verifier_of_null_target_proof(
    state_test: StateTestFiller,
    pre: Alloc,
) -> None:
    """
    Test for the claim of a proof frame with an empty target: its
    verifier is the frame's resolved target, the sender, and not the
    zero word of the empty target.
    """
    # With calldata, as the proof frame calls it, the sender accepts the
    # claim; without, as its `VERIFY` frame calls it, it approves.
    sender = pre.deploy_contract(
        code=Conditional(
            condition=Op.CALLDATASIZE, if_true=Op.STOP, if_false=APPROVE_ALL
        ),
        balance=FUNDS,
    )
    storage = Storage()
    code = (
        Op.SSTORE(
            storage.store_next(1, "resolved_target"), explicit_claim(sender)
        )
        + Op.SSTORE(
            storage.store_next(0, "empty_target"),
            Op.HASCLAIM(0, KEY, DIGEST),
        )
        + Op.STOP
    )
    recorder = pre.deploy_contract(
        code=code, storage=dict.fromkeys(storage, SENTINEL)
    )
    tx = Transaction(
        sender=sender,
        nonce=1,
        frames=[
            contract_claim(None),
            Frame.verify(),
            Frame.sender(target=recorder),
        ],
    )
    state_test(pre=pre, tx=tx, post={recorder: Account(storage=storage)})
