"""
Tests for the `HASCLAIM` instruction of
[EIP-8141: Frame Transaction](https://eips.ethereum.org/EIPS/eip-8141).

`HASCLAIM(verifier, offset, length)` pushes 1 when some proof frame of
the transaction proves, under `verifier`, exactly the claim
`k || m || key || msg` in the memory slice, and 0 otherwise. Most tests
write the claim with `has_claim` and have a contract store the result over
a sentinel, so a 0 is told apart from an instruction that never ran.
"""

from enum import StrEnum
from typing import Dict, List, Tuple

import pytest
from execution_testing import (
    Account,
    Address,
    Alloc,
    Block,
    BlockchainTestFiller,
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
    keccak256,
)
from execution_testing import Macros as Om
from execution_testing.base_types import encode_claim

from .helpers import APPROVE_ALL
from .proof_helpers import (
    DIGEST,
    LEANSPHINCS_KEY,
    LEANSPHINCS_PUBLIC_KEY,
    WIDE_DIGEST,
    has_claim,
    write_claim,
)
from .spec import Spec, ref_spec_8141

REFERENCE_SPEC_GIT_PATH = ref_spec_8141.git_path
REFERENCE_SPEC_VERSION = ref_spec_8141.version

pytestmark = pytest.mark.valid_from("Bogota")

KEY = Hash(0xC1A1)
"""Key of the claims proven under a contract verifier."""

FUNDS = 10**18
"""Balance of a contract sender: far above any `max_cost` here."""

CONTRACT_VERIFIER_GAS = 20_000
"""Execution budget of a contract verifier's proof frame."""

FRAME_GAS = 400_000
"""Execution budget of a frame whose code creates a contract."""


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
    """Return code testing for the claim of `key` and `DIGEST`."""
    return has_claim(verifier, key, DIGEST)


@pytest.mark.parametrize(
    "verifier,key,msg,proven",
    [
        # The sender's secp256k1 claim over the canonical signature hash,
        # which a zero `msg` in memory stands for.
        pytest.param("secp256k1", "sender", "sig_hash", True),
        pytest.param("secp256k1", "sender", "one", False),
        pytest.param("secp256k1", "sender", "digest", False),
        pytest.param("secp256k1", "sender_other_bit", "sig_hash", False),
        pytest.param("secp256k1", "sender_bit_160", "sig_hash", False),
        pytest.param("secp256k1_other_bit", "sender", "sig_hash", False),
        pytest.param("secp256k1_bit_160", "sender", "sig_hash", False),
        pytest.param("secp256k1_bit_255", "sender", "sig_hash", False),
        # A claim over an explicit digest under a contract verifier.
        pytest.param("contract", "key", "digest", True),
        pytest.param("contract", "key", "digest_other_bit", False),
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
    Test for a claim with each part exact, altered and misplaced: only
    the verifier, key and `msg` of one proof frame's claim, in that order,
    give 1.

    The verifier is compared as a whole word and the claim byte for byte,
    a zero `msg` in memory stands for the signature hash, and a claim is
    found under the verifier that accepted it and no other.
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
        "sig_hash": 0,
        "one": 1,
        "digest": digest,
        "digest_other_bit": digest ^ 1,
    }
    storage = Storage()
    code = (
        Op.SSTORE(
            storage.store_next(int(proven), "proven"),
            has_claim(words[verifier], words[key], words[msg]),
        )
        + Op.STOP
    )
    recorder = pre.deploy_contract(code=code, storage=storage.canary())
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
        post={recorder: Account(storage=storage)},
    )


SLOT_SIG_HASH = 1
"""Slot an earlier block stores the 32-byte signature hash in."""

SLOT_WIDE_SIG_HASH_LAST_32 = 2
"""Slot an earlier block stores the last 32 of the 40 hash bytes in."""


class WrittenSigHash(StrEnum):
    """The signature hash bytes a claim's `msg` spells out in memory."""

    SIG_HASH = "sig_hash"
    """The 32-byte hash, as a 32-byte `msg`."""

    PADDED_SIG_HASH = "padded_sig_hash"
    """The 32-byte hash followed by eight zero bytes, as a 40-byte `msg`."""

    WIDE_SIG_HASH = "wide_sig_hash"
    """The 40-byte hash, as a 40-byte `msg`."""


@pytest.mark.parametrize(
    "verifier,written,proven",
    [
        pytest.param(
            Spec.SECP256K1_VERIFIER,
            WrittenSigHash.SIG_HASH,
            True,
            id="secp256k1-sig_hash",
        ),
        pytest.param(
            Spec.SECP256K1_VERIFIER,
            WrittenSigHash.PADDED_SIG_HASH,
            False,
            id="secp256k1-padded_sig_hash",
        ),
        pytest.param(
            Spec.SECP256K1_VERIFIER,
            WrittenSigHash.WIDE_SIG_HASH,
            False,
            id="secp256k1-wide_sig_hash",
        ),
        pytest.param(
            Spec.LEANSPHINCS_VERIFIER,
            WrittenSigHash.WIDE_SIG_HASH,
            True,
            id="leansphincs-wide_sig_hash",
        ),
        pytest.param(
            Spec.LEANSPHINCS_VERIFIER,
            WrittenSigHash.SIG_HASH,
            False,
            id="leansphincs-sig_hash",
        ),
        pytest.param(
            Spec.LEANSPHINCS_VERIFIER,
            WrittenSigHash.PADDED_SIG_HASH,
            False,
            id="leansphincs-padded_sig_hash",
        ),
    ],
)
def test_hasclaim_literal_sig_hash(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
    verifier: Address,
    written: WrittenSigHash,
    proven: bool,
) -> None:
    """
    Test for a protocol verifier's claim over the signature hash, proven
    with a zero `msg`, with the hash written out as the `msg`: it is found
    only over the hash of the claim's own length, not over the other
    hash, nor over the 32-byte hash padded to 40 bytes.
    """
    sender = pre.fund_eoa()
    proofs = [Frame.proof(sender)]
    if verifier == Spec.SECP256K1_VERIFIER:
        key: bytes = bytes(sender)
    elif verifier == Spec.LEANSPHINCS_VERIFIER:
        key = bytes(LEANSPHINCS_PUBLIC_KEY)
        proofs.append(Frame.proof(LEANSPHINCS_KEY))
    else:
        raise ValueError(verifier)

    if written == WrittenSigHash.SIG_HASH:
        msg_length = 32
    elif written in (
        WrittenSigHash.PADDED_SIG_HASH,
        WrittenSigHash.WIDE_SIG_HASH,
    ):
        msg_length = Spec.WIDE_SIG_HASH_LENGTH
    else:
        raise ValueError(written)
    # The first 32 hash bytes, followed by zero bytes up to `msg_length`.
    claim_code, length, memory_size = write_claim(
        key, Op.SLOAD(SLOT_SIG_HASH), msg_length=msg_length
    )
    if written == WrittenSigHash.WIDE_SIG_HASH:
        # The last 32 of the 40 hash bytes, over the first 24 again.
        msg_start = length - msg_length
        claim_code += Op.MSTORE(
            msg_start + msg_length - 32,
            Op.SLOAD(SLOT_WIDE_SIG_HASH_LAST_32),
            old_memory_size=memory_size,
            new_memory_size=memory_size,
        )

    storage = Storage()
    # A transaction cannot read its own signature hash, so an earlier
    # block stores it.
    recorder = pre.deploy_contract(
        code=Conditional(
            condition=Op.CALLDATASIZE,
            if_true=Op.SSTORE(SLOT_SIG_HASH, Op.CALLDATALOAD(0))
            + Op.SSTORE(
                SLOT_WIDE_SIG_HASH_LAST_32,
                Op.CALLDATALOAD(Spec.WIDE_SIG_HASH_LENGTH - 32),
            ),
            if_false=claim_code
            + Op.SSTORE(
                storage.store_next(int(proven), "proven"),
                Op.HASCLAIM(
                    verifier,
                    0,
                    length,
                    data_size=length,
                    old_memory_size=memory_size,
                    new_memory_size=memory_size,
                ),
            ),
        )
        + Op.STOP,
        storage=storage.canary(),
    )
    tx = Transaction(
        sender=sender,
        frames=[
            *proofs,
            Frame.verify(),
            Frame.sender(target=recorder),
        ],
    )
    wide_sig_hash = bytes(tx.signature_hash_40)
    store = Transaction(sender=pre.fund_eoa(), to=recorder, data=wide_sig_hash)
    storage[SLOT_SIG_HASH] = wide_sig_hash[:32]
    storage[SLOT_WIDE_SIG_HASH_LAST_32] = wide_sig_hash[-32:]
    blockchain_test(
        pre=pre,
        blocks=[Block(txs=[store]), Block(txs=[tx])],
        post={recorder: Account(storage=storage)},
    )


def test_hasclaim_leansphincs_key(
    state_test: StateTestFiller,
    pre: Alloc,
) -> None:
    """
    Test for a leanSPHINCS claim under the keys and messages it could be
    taken for: the claim is under the whole 40-byte public key, over the
    whole 40-byte message, and under neither the public key's first 32
    bytes, nor its last 32 bytes, nor its hash, nor over the message's
    first 32 bytes.
    """
    sender = pre.fund_eoa()
    public_key = bytes(LEANSPHINCS_PUBLIC_KEY)
    assert bytes(LEANSPHINCS_KEY) == public_key
    storage = Storage()
    code = (
        Op.SSTORE(
            storage.store_next(1, "public_key"),
            has_claim(Spec.LEANSPHINCS_VERIFIER, public_key, WIDE_DIGEST),
        )
        + Op.SSTORE(
            storage.store_next(0, "msg_start"),
            has_claim(Spec.LEANSPHINCS_VERIFIER, public_key, DIGEST),
        )
        + Op.SSTORE(
            storage.store_next(0, "public_key_start"),
            has_claim(Spec.LEANSPHINCS_VERIFIER, public_key[:32], WIDE_DIGEST),
        )
        + Op.SSTORE(
            storage.store_next(0, "public_key_end"),
            has_claim(
                Spec.LEANSPHINCS_VERIFIER, public_key[-32:], WIDE_DIGEST
            ),
        )
        + Op.SSTORE(
            storage.store_next(0, "public_key_hash"),
            has_claim(
                Spec.LEANSPHINCS_VERIFIER, keccak256(public_key), WIDE_DIGEST
            ),
        )
        + Op.STOP
    )
    recorder = pre.deploy_contract(code=code, storage=storage.canary())
    tx = Transaction(
        sender=sender,
        frames=[
            Frame.proof(sender),
            Frame.proof(LEANSPHINCS_KEY, msg=WIDE_DIGEST),
            Frame.verify(),
            Frame.sender(target=recorder),
        ],
    )
    state_test(pre=pre, tx=tx, post={recorder: Account(storage=storage)})


LONG_KEY = bytes(range(1, 34))
"""A key one byte longer than a word."""

MAX_KEY = b"\x0c" * Spec.MAX_CLAIM_FIELD_LENGTH
MAX_MSG = b"\x0d" * Spec.MAX_CLAIM_FIELD_LENGTH

SIG_HASH_KEY = Hash(0xC1A2)
"""Key of the only claim proven over the 32-byte signature hash."""

LITERAL_ZERO_KEY = Hash(0xC1A3)
"""Key of the only claim proven over a literal 41-byte zero `msg`."""


@pytest.mark.parametrize(
    "key,msg,msg_length,proven",
    [
        # The 40-byte signature hash, which a zero 40-byte `msg` stands
        # for in memory as in a proof frame, and the 32-byte one, which no
        # proof frame here claims.
        pytest.param(KEY, None, 40, True, id="wide_sig_hash"),
        pytest.param(KEY, None, 32, False, id="sig_hash"),
        # A 40-byte `msg` zero only in its first 32 bytes is literal.
        pytest.param(
            KEY,
            bytes(32) + b"\x01" + bytes(7),
            40,
            False,
            id="wide_msg_zero_first_32",
        ),
        # A 40-byte `msg` that is not zero.
        pytest.param(KEY, WIDE_DIGEST, 40, True, id="wide_digest"),
        pytest.param(KEY, DIGEST, 32, False, id="wide_digest_first_32"),
        # A zero `msg` of another length stands for itself.
        pytest.param(KEY, bytes(33), 33, True, id="zero_33_byte_msg"),
        pytest.param(KEY, bytes(64), 64, True, id="zero_64_byte_msg"),
        pytest.param(KEY, bytes(39), 39, False, id="zero_39_byte_msg"),
        # A zero `msg` of another length is not cut or padded to a
        # signature hash's length, on either side of the comparison.
        pytest.param(
            KEY, None, 41, False, id="zero_41_byte_msg_not_wide_sig_hash"
        ),
        pytest.param(LITERAL_ZERO_KEY, None, 41, True, id="zero_41_byte_msg"),
        pytest.param(
            LITERAL_ZERO_KEY,
            None,
            40,
            False,
            id="wide_sig_hash_not_zero_41_byte_msg",
        ),
        # The two signature hashes share a prefix, but a claim over one
        # does not stand for a claim over the other.
        pytest.param(
            SIG_HASH_KEY, None, 32, True, id="sig_hash_of_32_byte_claim"
        ),
        pytest.param(
            SIG_HASH_KEY,
            None,
            40,
            False,
            id="wide_sig_hash_not_sig_hash",
        ),
        pytest.param(
            SIG_HASH_KEY,
            None,
            33,
            False,
            id="zero_33_byte_msg_not_sig_hash",
        ),
        # A key longer than a word, and the same bytes split otherwise.
        pytest.param(LONG_KEY, DIGEST, 32, True, id="long_key"),
        pytest.param(
            LONG_KEY[:32],
            LONG_KEY[32:] + bytes(DIGEST),
            33,
            False,
            id="long_key_split_into_msg",
        ),
        # The longest claim.
        pytest.param(MAX_KEY, MAX_MSG, 64, True, id="max_lengths"),
        pytest.param(
            MAX_KEY,
            MAX_MSG[:-1] + b"\x00",
            64,
            False,
            id="max_lengths_last_byte",
        ),
    ],
)
def test_hasclaim_claim_forms(
    state_test: StateTestFiller,
    pre: Alloc,
    key: bytes,
    msg: bytes | Bytecode | None,
    msg_length: int,
    proven: bool,
) -> None:
    """
    Test for claims of every length of `key` and `msg` among proof frames
    of claims of several lengths: a claim is found only when its lengths
    and all of its bytes match a resolved claim.

    A zero `msg` of 32 or 40 bytes, in memory as in a proof frame,
    resolves to the signature hash of that length, and a zero `msg` of
    another length is literal.
    """
    sender = pre.fund_eoa()
    verifier = pre.deploy_contract(code=Op.STOP)
    proofs = [
        Frame.proof(
            key=proven_key,
            msg=proven_msg,
            proof=b"",
            target=verifier,
            gas_limit=CONTRACT_VERIFIER_GAS,
        )
        for proven_key, proven_msg in [
            (KEY, bytes(40)),
            (KEY, WIDE_DIGEST),
            (KEY, bytes(33)),
            (KEY, bytes(64)),
            (LONG_KEY, DIGEST),
            (MAX_KEY, MAX_MSG),
            (SIG_HASH_KEY, bytes(32)),
            (LITERAL_ZERO_KEY, bytes(41)),
        ]
    ]
    storage = Storage()
    code = (
        Op.SSTORE(
            storage.store_next(int(proven), "proven"),
            has_claim(verifier, key, msg, msg_length=msg_length),
        )
        + Op.STOP
    )
    recorder = pre.deploy_contract(code=code, storage=storage.canary())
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


def write_memory(data: bytes) -> Tuple[Bytecode, int]:
    """
    Return code writing `data` to memory from offset zero in whole words,
    and the memory size it leaves from empty memory.
    """
    code = Bytecode()
    for at in range(0, len(data), 32):
        code += Op.MSTORE(
            at,
            data[at : at + 32].ljust(32, b"\x00"),
            old_memory_size=at,
            new_memory_size=at + 32,
        )
    return code, (len(data) + 31) // 32 * 32


@pytest.mark.parametrize(
    "slice_bytes,proven",
    [
        # The two claims proven, written alone.
        pytest.param(encode_claim(KEY, DIGEST), True, id="digest_claim"),
        pytest.param(encode_claim(KEY, bytes(32)), True, id="sig_hash_claim"),
        # A proven claim followed by a byte past its end.
        pytest.param(
            encode_claim(KEY, DIGEST) + b"\x00",
            False,
            id="digest_claim_trailing_byte",
        ),
        pytest.param(
            encode_claim(KEY, bytes(32)) + b"\x00",
            False,
            id="sig_hash_claim_trailing_byte",
        ),
        pytest.param(
            encode_claim(KEY, bytes(32)) + bytes(32),
            False,
            id="sig_hash_claim_trailing_word",
        ),
        # Length bytes out of range, or longer than the slice.
        pytest.param(
            bytes([31, 32]) + bytes(KEY)[1:] + bytes(DIGEST) + b"\x00",
            False,
            id="key_length_31",
        ),
        pytest.param(
            bytes([32, 65]) + bytes(KEY) + bytes(DIGEST) + bytes(64),
            False,
            id="msg_length_65",
        ),
        pytest.param(
            bytes([32, 33]) + bytes(KEY) + bytes(DIGEST),
            False,
            id="msg_past_slice",
        ),
        # A key that no proof frame can claim.
        pytest.param(encode_claim(bytes(32), DIGEST), False, id="zero_key"),
    ],
)
@pytest.mark.parametrize(
    "offset",
    [pytest.param(0, id="aligned"), pytest.param(1, id="unaligned")],
)
def test_hasclaim_slice_not_one_claim(
    state_test: StateTestFiller,
    pre: Alloc,
    slice_bytes: bytes,
    proven: bool,
    offset: int,
) -> None:
    """
    Test for memory slices that hold a proven claim and more, or no claim
    at all: only a slice that is exactly one claim is resolved and
    compared, so a proven claim with bytes after it is not found, and
    neither is a slice whose length bytes no claim can have. The slice
    is read from `offset`, also off a word boundary.
    """
    sender = pre.fund_eoa()
    verifier = pre.deploy_contract(code=Op.STOP)
    write, memory_size = write_memory(bytes(offset) + slice_bytes)
    storage = Storage()
    code = (
        Op.SSTORE(
            storage.store_next(int(proven), "proven"),
            write
            + Op.HASCLAIM(
                verifier,
                offset,
                len(slice_bytes),
                data_size=len(slice_bytes),
                old_memory_size=memory_size,
                new_memory_size=memory_size,
            ),
        )
        + Op.STOP
    )
    recorder = pre.deploy_contract(code=code, storage=storage.canary())
    tx = Transaction(
        sender=sender,
        frames=[
            Frame.proof(sender),
            contract_claim(verifier),
            contract_claim(verifier, msg=None),
            Frame.verify(),
            Frame.sender(target=recorder),
        ],
    )
    state_test(pre=pre, tx=tx, post={recorder: Account(storage=storage)})


HASCLAIM_LENGTH_CASES = [
    pytest.param(0, 0, id="zero_length"),
    pytest.param(0, Spec.MIN_CLAIM_LENGTH - 1, id="below_min_length"),
    pytest.param(0, Spec.MAX_CLAIM_LENGTH + 1, id="above_max_length"),
    pytest.param(
        2**256 - 1,
        Spec.MAX_CLAIM_LENGTH + 1,
        id="max_offset_above_max_length",
    ),
    pytest.param(2**256 - 1, 2**256 - 1, id="max_offset_max_length"),
    pytest.param(0x1000, Spec.MIN_CLAIM_LENGTH, id="far_min_length"),
    # Three whole words, so no word is rounded up.
    pytest.param(0x1000, 96, id="far_whole_words"),
    pytest.param(0x1001, Spec.MAX_CLAIM_LENGTH, id="far_max_length"),
]
"""
Memory slices `HASCLAIM` tests, by offset and length: slices outside the
bounds of a claim's length, even at the greatest offset, and unproven
claims within them far into memory.
"""


def hasclaim_slice(verifier: Address, offset: int, length: int) -> Bytecode:
    """
    Return `HASCLAIM` testing the slice at `offset` of `length`, with the
    memory it expands from empty memory.
    """
    reads = Spec.MIN_CLAIM_LENGTH <= length <= Spec.MAX_CLAIM_LENGTH
    return Op.HASCLAIM(
        verifier,
        offset,
        length,
        data_size=length,
        new_memory_size=(offset + length + 31) // 32 * 32 if reads else 0,
    )


@pytest.mark.parametrize("offset,length", HASCLAIM_LENGTH_CASES)
def test_hasclaim_length_bounds(
    state_test: StateTestFiller,
    pre: Alloc,
    offset: int,
    length: int,
) -> None:
    """
    Test for a claim in a memory slice of each length: a slice longer or
    shorter than any claim is not read, so memory does not grow and any
    offset is admitted, while a slice of a claim's length expands memory
    even when no proof frame proves its claim.
    """
    sender = pre.fund_eoa()
    verifier = pre.deploy_contract(code=Op.STOP)
    reads = Spec.MIN_CLAIM_LENGTH <= length <= Spec.MAX_CLAIM_LENGTH
    storage = Storage()
    code = (
        Op.SSTORE(
            storage.store_next(0, "proven"),
            hasclaim_slice(verifier, offset, length),
        )
        + Op.SSTORE(
            storage.store_next(
                (offset + length + 31) // 32 * 32 if reads else 0,
                "memory_size",
            ),
            Op.MSIZE,
        )
        + Op.STOP
    )
    recorder = pre.deploy_contract(code=code, storage=storage.canary())
    tx = Transaction(
        sender=sender,
        frames=[
            Frame.proof(sender),
            contract_claim(verifier),
            Frame.verify(),
            Frame.sender(target=recorder),
        ],
    )
    state_test(pre=pre, tx=tx, post={recorder: Account(storage=storage)})


@pytest.mark.parametrize("offset,length", HASCLAIM_LENGTH_CASES)
@pytest.mark.parametrize(
    "gas_delta,outcome",
    [
        pytest.param(0, FrameOutcome.SUCCESS, id="exact"),
        pytest.param(-1, FrameOutcome.HALT, id="one_short"),
    ],
)
def test_hasclaim_length_gas(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    offset: int,
    length: int,
    gas_delta: int,
    outcome: FrameOutcome,
) -> None:
    """
    Budget a frame exactly for one `HASCLAIM` of a memory slice of each
    length, and one gas less: a slice longer or shorter than any claim
    costs the base cost alone, and a slice of a claim's length also its
    words and the memory it expands.
    """
    sender = pre.fund_eoa()
    verifier = pre.deploy_contract(code=Op.STOP)
    code = hasclaim_slice(verifier, offset, length)
    probe = pre.deploy_contract(code=code)
    tx = Transaction(
        sender=sender,
        frames=[
            Frame.proof(sender),
            contract_claim(verifier),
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


def test_hasclaim_without_proof_frames(
    state_test: StateTestFiller,
    pre: Alloc,
) -> None:
    """
    Test for claims in a transaction without proof frames: the
    instruction pushes 0 and does not halt, even for a claim that a
    frame of another mode carries as its data.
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
            has_claim(Spec.SECP256K1_VERIFIER, sender),
        )
        # The claim in the `VERIFY` frame's data, under that frame's
        # target.
        + Op.SSTORE(
            storage.store_next(0, "verify_frame_claim"),
            explicit_claim(sender),
        )
        + Op.SSTORE(storage.store_next(0, "zero_words"), Op.HASCLAIM(0, 0, 0))
        + Op.STOP
    )
    recorder = pre.deploy_contract(code=code, storage=storage.canary())
    # The sender's proof frame in all but its mode: it proves nothing.
    sender_claim = Frame.default(
        target=Spec.SECP256K1_VERIFIER,
        data=encode_claim(Hash(sender, left_padding=True), bytes(32)),
    )
    tx = Transaction(
        sender=sender,
        nonce=1,
        frames=[
            sender_claim,
            Frame.verify(data=encode_claim(KEY, DIGEST)),
            sender_claim.copy(mode=Spec.MODE_SENDER),
            Frame.sender(target=recorder),
        ],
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
    transaction with several proof frames: the instruction's cost depends
    on the claim's length and the memory it expands, whatever the number
    of claims it is tested against.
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
        recorder = pre.deploy_contract(code=Op.SSTORE(0, result) + Op.STOP)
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
    callee = pre.deploy_contract(
        code=Op.MSTORE(0, explicit_claim(verifier)) + Op.RETURN(0, 32)
    )
    result = Op.POP(
        call_opcode(gas=Op.GAS, address=callee, ret_offset=0, ret_size=32)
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
    recorder = pre.deploy_contract(code=code, storage=storage.canary())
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
    recorder_code = record + Op.STOP
    recorder = pre.deploy_contract(code=recorder_code)
    reverting = Frame.sender(
        target=reverter, code=reverter_code, outcome=FrameOutcome.REVERT
    )
    recording = Frame.sender(
        target=recorder, code=recorder_code, pin_gas=False
    )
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
            has_claim(0, KEY, DIGEST),
        )
        + Op.STOP
    )
    recorder = pre.deploy_contract(code=code, storage=storage.canary())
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
