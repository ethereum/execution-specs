"""
Tests for signatures that a signer vouches for, under
[EIP-8151: Account Code Restricted ecRecover](https://eips.ethereum.org/EIPS/eip-8151).

A signer whose code is not a delegation designation is still returned for
one exact input while its own transient storage holds a non-zero value under
the key derived from that input. The lookup costs nothing, is not an access,
and the vouch ends with the transient storage that holds it.
"""

from dataclasses import replace
from typing import Callable

import pytest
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
    CodeGasMeasure,
    Conditional,
    Fork,
    Frame,
    Hash,
    Op,
    StateTestFiller,
    Storage,
    Transaction,
    TransactionException,
)

from ...frontier.precompiles.spec import EcrecoverInput
from ..eip8141_frame_transactions.spec import Spec as Spec8141
from .helpers import (
    INPUT_SIZE,
    OUTPUT_OFFSET,
    REJECTED_INPUTS,
    SECP256K1N,
    SENTINEL,
    VOUCH_ARGS_OFFSET,
    VOUCH_ARGS_SIZE,
    VOUCH_CODE,
    malleated,
    recover,
    rejected_input,
    signed_input,
    store_metered_recovery,
    store_recovery,
    vouch_slot,
    write_vouch,
)
from .spec import Spec, ref_spec_8151

REFERENCE_SPEC_GIT_PATH = ref_spec_8151.git_path
REFERENCE_SPEC_VERSION = ref_spec_8151.version

pytestmark = pytest.mark.valid_from("EIP8151")

LOAD_INPUT = Op.CALLDATACOPY(0, 0, INPUT_SIZE)
"""Copy the ecrecover input that the call data starts with into memory."""

APPROVE_ALL = Op.APPROVE(0, 0, Spec8141.APPROVE_EXECUTION_AND_PAYMENT)
"""Code of a sender that approves the transaction unconditionally."""

VOUCH_CALL_GAS = 10_000
"""
Gas for a call of `VOUCH_CODE` that is expected to halt. The halt burns all
of it, so the exact amount does not matter: it only has to be small enough
to leave the caller gas for what follows.
"""


def slot_of(preimage: bytes) -> int:
    """Return `preimage` hashed into a transient storage key."""
    return int.from_bytes(Bytes(preimage).keccak256())


@pytest.mark.parametrize(
    "value",
    [
        pytest.param(1, id="one"),
        # Zero in every byte but the first, so reading only the low end of
        # the word finds no vouch.
        pytest.param(1 << 255, id="high-bit"),
        pytest.param(2**256 - 1, id="max"),
    ],
)
# Giving an account code is a pre-state only a filled test can hold.
@pytest.mark.pre_alloc_mutable
@pytest.mark.with_all_call_opcodes
def test_vouched_signer_returned(
    state_test: StateTestFiller,
    pre: Alloc,
    call_opcode: Op,
    value: int,
) -> None:
    """
    Test that ecrecover withholds a signer with code until the signer holds
    a non-zero value under the input's vouch key, and returns it from then
    on.
    """
    signer = pre.fund_eoa(code=VOUCH_CODE)
    slot = vouch_slot(signed_input(signer))

    storage = Storage()
    caller = pre.deploy_contract(
        LOAD_INPUT
        + store_recovery(
            storage, SENTINEL, label="unvouched", call_opcode=call_opcode
        )
        + Op.SSTORE(
            storage.store_next(1, "vouch_call"),
            write_vouch(signer, slot, value=value),
        )
        + store_recovery(
            storage, signer, label="vouched", call_opcode=call_opcode
        )
        + Op.SSTORE(
            storage.store_next(32, "returndatasize"), Op.RETURNDATASIZE
        ),
        storage=storage.canary(),
    )

    tx = Transaction(
        to=caller, data=signed_input(signer), sender=pre.fund_eoa()
    )

    state_test(pre=pre, post={caller: Account(storage=storage)}, tx=tx)


@pytest.mark.pre_alloc_mutable
def test_vouch_follows_slot_value(
    state_test: StateTestFiller,
    pre: Alloc,
) -> None:
    """
    Test that a zero written to the vouch key is no vouch, and that
    clearing the key withdraws a vouch within the same transaction.
    """
    signer = pre.fund_eoa(code=VOUCH_CODE)
    slot = vouch_slot(signed_input(signer))

    storage = Storage()
    caller = pre.deploy_contract(
        LOAD_INPUT
        + Op.POP(write_vouch(signer, slot, value=0))
        + store_recovery(storage, SENTINEL, label="zero_written")
        + Op.POP(write_vouch(signer, slot, value=1))
        + store_recovery(storage, signer, label="vouched")
        + Op.POP(write_vouch(signer, slot, value=0))
        + store_recovery(storage, SENTINEL, label="cleared"),
        storage=storage.canary(),
    )

    tx = Transaction(
        to=caller, data=signed_input(signer), sender=pre.fund_eoa()
    )

    state_test(pre=pre, post={caller: Account(storage=storage)}, tx=tx)


# The positive tests already catch a client that derives one wrong key.
# These cases catch one that accepts a second key next to the right one.
@pytest.mark.parametrize(
    "other_slot",
    [
        pytest.param(
            lambda signed: vouch_slot(
                replace(signed, msg_hash=signed.msg_hash ^ 1)
            ),
            id="other-hash",
        ),
        pytest.param(
            lambda signed: vouch_slot(replace(signed, v=27 + 28 - signed.v)),
            id="other-v",
        ),
        pytest.param(
            lambda signed: vouch_slot(replace(signed, r=signed.r ^ 1)),
            id="other-r",
        ),
        pytest.param(
            lambda signed: vouch_slot(replace(signed, s=signed.s ^ 1)),
            id="other-s",
        ),
        pytest.param(
            lambda signed: vouch_slot(malleated(signed)), id="malleated"
        ),
        # Derivations a client could mistake for the specified one.
        pytest.param(lambda signed: slot_of(bytes(signed)), id="no-prefix"),
        pytest.param(
            lambda signed: slot_of(b"EIP-8151 vouch" + bytes(signed)),
            id="unhashed-prefix",
        ),
        pytest.param(
            lambda signed: slot_of(
                Spec.VOUCH_PREFIX
                + bytes(signed)[:32]
                + bytes([signed.v])
                + bytes(signed)[64:]
            ),
            id="one-byte-v",
        ),
        pytest.param(
            lambda signed: slot_of(
                Spec.VOUCH_PREFIX
                + bytes(signed)[:32]
                + bytes(signed)[64:]
                + bytes(signed)[32:64]
            ),
            id="v-last",
        ),
        pytest.param(
            lambda signed: slot_of(bytes(signed) + Spec.VOUCH_PREFIX),
            id="prefix-last",
        ),
        pytest.param(
            lambda signed: slot_of(Spec.VOUCH_PREFIX + bytes(signed)[:32]),
            id="hash-only",
        ),
    ],
)
@pytest.mark.pre_alloc_mutable
def test_vouch_under_another_key(
    state_test: StateTestFiller,
    pre: Alloc,
    other_slot: Callable[[EcrecoverInput], int],
) -> None:
    """
    Test that a value under any key but the one derived from the prefix and
    the four input words, in order, does not vouch for the input.
    """
    signer = pre.fund_eoa(code=VOUCH_CODE)
    signed = signed_input(signer)

    storage = Storage()
    caller = pre.deploy_contract(
        LOAD_INPUT
        + Op.POP(write_vouch(signer, other_slot(signed)))
        + store_recovery(storage, SENTINEL, label="other_key")
        + Op.POP(write_vouch(signer, vouch_slot(signed)))
        + store_recovery(storage, signer, label="vouch_key"),
        storage=storage.canary(),
    )

    tx = Transaction(to=caller, data=signed, sender=pre.fund_eoa())

    state_test(pre=pre, post={caller: Account(storage=storage)}, tx=tx)


@pytest.mark.parametrize(
    "signatures",
    [
        pytest.param(
            lambda signer: (
                signed_input(signer),
                malleated(signed_input(signer)),
            ),
            id="malleated",
        ),
        # The malleated form recovers the signer too, so vouching for it
        # returns the signer while the original stays withheld.
        pytest.param(
            lambda signer: (
                malleated(signed_input(signer)),
                signed_input(signer),
            ),
            id="malleated-vouched",
        ),
        pytest.param(
            lambda signer: (
                signed_input(signer),
                EcrecoverInput(1, *signer.sign_digest(Hash(1))),
            ),
            id="other-hash",
        ),
    ],
)
@pytest.mark.pre_alloc_mutable
def test_vouch_covers_one_signature(
    state_test: StateTestFiller,
    pre: Alloc,
    signatures: Callable[[EOA], tuple[EcrecoverInput, EcrecoverInput]],
) -> None:
    """
    Test that a vouch for one signature leaves the signer withheld for
    another signature of the same key, including the malleated form of the
    vouched one over the same hash.
    """
    signer = pre.fund_eoa(code=VOUCH_CODE)
    vouched, other = signatures(signer)

    storage = Storage()
    caller = pre.deploy_contract(
        Op.POP(write_vouch(signer, vouch_slot(vouched)))
        + Op.CALLDATACOPY(0, INPUT_SIZE, INPUT_SIZE)
        + store_recovery(storage, SENTINEL, label="other")
        + LOAD_INPUT
        + store_recovery(storage, signer, label="vouched"),
        storage=storage.canary(),
    )

    tx = Transaction(
        to=caller,
        data=bytes(vouched) + bytes(other),
        sender=pre.fund_eoa(),
    )

    state_test(pre=pre, post={caller: Account(storage=storage)}, tx=tx)


def _signed_input_ending_in_zero(signer: EOA) -> EcrecoverInput:
    """
    Return a signature of `signer` whose last byte is zero, so that the
    input can be passed one byte short.
    """
    for counter in range(1, 2**16):
        digest = Hash(counter)
        v, r, s = signer.sign_digest(digest)
        if s % 256 == 0:
            return EcrecoverInput(int.from_bytes(digest), v, r, s)
    raise ValueError("no signature ending in a zero byte found")


@pytest.mark.parametrize(
    "input_size",
    [
        pytest.param(INPUT_SIZE - 1, id="one-byte-short"),
        # The extra word is the output word, which holds the sentinel.
        pytest.param(INPUT_SIZE + 32, id="one-word-long"),
    ],
)
@pytest.mark.pre_alloc_mutable
def test_vouch_key_from_input_words(
    state_test: StateTestFiller,
    pre: Alloc,
    input_size: int,
) -> None:
    """
    Test that the vouch key is derived from the four words recovery reads,
    zero-padded or truncated, and not from the call data as it was passed.
    """
    signer = pre.fund_eoa(code=VOUCH_CODE)
    signed = _signed_input_ending_in_zero(signer)
    words = bytes(signed)
    if input_size < INPUT_SIZE:
        passed = words[:input_size]
    else:
        passed = words + SENTINEL.to_bytes(32) * (
            (input_size - INPUT_SIZE) // 32
        )
    assert len(passed) == input_size

    storage = Storage()
    caller = pre.deploy_contract(
        LOAD_INPUT
        + Op.POP(write_vouch(signer, slot_of(Spec.VOUCH_PREFIX + passed)))
        + store_recovery(
            storage, SENTINEL, label="passed_bytes", args_size=input_size
        )
        + Op.POP(write_vouch(signer, vouch_slot(words)))
        + store_recovery(
            storage, signer, label="input_words", args_size=input_size
        ),
        storage=storage.canary(),
    )

    tx = Transaction(to=caller, data=signed, sender=pre.fund_eoa())

    state_test(pre=pre, post={caller: Account(storage=storage)}, tx=tx)


@pytest.mark.parametrize(
    "writer,write_succeeds",
    [
        pytest.param("other-account", True, id="other-account"),
        pytest.param("delegatecall", True, id="delegatecall-signer-code"),
        pytest.param("callcode", True, id="callcode-signer-code"),
        # A static call cannot write transient storage.
        pytest.param("staticcall", False, id="staticcall-signer"),
    ],
)
@pytest.mark.pre_alloc_mutable
def test_write_outside_signer_storage(
    state_test: StateTestFiller,
    pre: Alloc,
    writer: str,
    write_succeeds: bool,
) -> None:
    """
    Test that only a value in the signer's own transient storage vouches:
    the same key written by another account, or by the signer's code
    running in the caller's context, leaves the signer withheld.
    """
    signer = pre.fund_eoa(code=VOUCH_CODE)
    slot = vouch_slot(signed_input(signer))

    if writer == "other-account":
        write = write_vouch(pre.deploy_contract(VOUCH_CODE), slot)
    elif writer == "delegatecall":
        write = write_vouch(signer, slot, call_opcode=Op.DELEGATECALL)
    elif writer == "callcode":
        write = write_vouch(signer, slot, call_opcode=Op.CALLCODE)
    elif writer == "staticcall":
        # The write halts and burns the gas it was given, so it gets a
        # fixed amount and leaves the rest for the recoveries.
        write = write_vouch(
            signer, slot, call_opcode=Op.STATICCALL, gas=VOUCH_CALL_GAS
        )
    else:
        raise ValueError(f"unknown writer: {writer}")

    storage = Storage()
    caller = pre.deploy_contract(
        LOAD_INPUT
        + Op.SSTORE(storage.store_next(int(write_succeeds), "write"), write)
        + store_recovery(storage, SENTINEL, label="foreign_write")
        + Op.POP(write_vouch(signer, slot))
        + store_recovery(storage, signer, label="own_write"),
        storage=storage.canary(),
    )

    tx = Transaction(
        to=caller, data=signed_input(signer), sender=pre.fund_eoa()
    )

    state_test(pre=pre, post={caller: Account(storage=storage)}, tx=tx)


@pytest.mark.pre_alloc_mutable
@pytest.mark.with_all_call_opcodes
def test_signer_writes_through_helper(
    state_test: StateTestFiller,
    pre: Alloc,
    call_opcode: Op,
) -> None:
    """
    Test that code the signer runs in its own context writes a vouch, while
    code the signer calls writes to the called account and vouches for
    nothing.
    """
    helper = pre.deploy_contract(VOUCH_CODE)
    signer = pre.fund_eoa(
        code=Op.CALLDATACOPY(0, 0, VOUCH_ARGS_SIZE)
        + Op.POP(
            call_opcode(
                gas=Op.GAS,
                address=helper,
                args_offset=0,
                args_size=VOUCH_ARGS_SIZE,
            )
        )
    )

    if call_opcode in (Op.DELEGATECALL, Op.CALLCODE):
        output = int.from_bytes(signer)
    elif call_opcode in (Op.CALL, Op.STATICCALL):
        output = SENTINEL
    else:
        raise ValueError(f"unknown call opcode: {call_opcode}")

    storage = Storage()
    caller = pre.deploy_contract(
        LOAD_INPUT
        + Op.SSTORE(
            storage.store_next(1, "signer_call"),
            write_vouch(signer, vouch_slot(signed_input(signer))),
        )
        + store_recovery(storage, output, label="recovery"),
        storage=storage.canary(),
    )

    tx = Transaction(
        to=caller, data=signed_input(signer), sender=pre.fund_eoa()
    )

    state_test(pre=pre, post={caller: Account(storage=storage)}, tx=tx)


@pytest.mark.parametrize(
    "voucher_exit,voucher_succeeds",
    [
        pytest.param(Op.STOP, True, id="success"),
        pytest.param(Op.REVERT(0, 0), False, id="revert"),
        pytest.param(Op.INVALID, False, id="invalid"),
    ],
)
@pytest.mark.pre_alloc_mutable
def test_vouch_in_reverted_call(
    state_test: StateTestFiller,
    pre: Alloc,
    voucher_exit: Bytecode,
    voucher_succeeds: bool,
) -> None:
    """
    Test that a vouch written in a call that fails is undone with it, and
    that one written in a call that returns outlives the call.
    """
    signer = pre.fund_eoa(code=VOUCH_CODE)
    slot = vouch_slot(signed_input(signer))

    voucher = pre.deploy_contract(
        Op.POP(write_vouch(signer, slot)) + voucher_exit
    )

    storage = Storage()
    caller = pre.deploy_contract(
        LOAD_INPUT
        + Op.SSTORE(
            storage.store_next(int(voucher_succeeds), "voucher_call"),
            Op.CALL(gas=Op.GAS, address=voucher),
        )
        + store_recovery(
            storage, signer if voucher_succeeds else SENTINEL, label="after"
        ),
        storage=storage.canary(),
    )

    tx = Transaction(
        to=caller, data=signed_input(signer), sender=pre.fund_eoa()
    )

    state_test(pre=pre, post={caller: Account(storage=storage)}, tx=tx)


@pytest.mark.parametrize(
    "clearer_exit,clearer_succeeds",
    [
        pytest.param(Op.STOP, True, id="success"),
        pytest.param(Op.REVERT(0, 0), False, id="revert"),
        pytest.param(Op.INVALID, False, id="invalid"),
    ],
)
@pytest.mark.pre_alloc_mutable
def test_vouch_cleared_in_reverted_call(
    state_test: StateTestFiller,
    pre: Alloc,
    clearer_exit: Bytecode,
    clearer_succeeds: bool,
) -> None:
    """
    Test that a vouch cleared in a call that fails is restored with it, and
    that one cleared in a call that returns stays cleared.
    """
    signer = pre.fund_eoa(code=VOUCH_CODE)
    slot = vouch_slot(signed_input(signer))

    clearer = pre.deploy_contract(
        Op.POP(write_vouch(signer, slot, value=0)) + clearer_exit
    )

    storage = Storage()
    caller = pre.deploy_contract(
        LOAD_INPUT
        + Op.POP(write_vouch(signer, slot))
        + store_recovery(storage, signer, label="vouched")
        + Op.SSTORE(
            storage.store_next(int(clearer_succeeds), "clearer_call"),
            Op.CALL(gas=Op.GAS, address=clearer),
        )
        + store_recovery(
            storage, SENTINEL if clearer_succeeds else signer, label="after"
        ),
        storage=storage.canary(),
    )

    tx = Transaction(
        to=caller, data=signed_input(signer), sender=pre.fund_eoa()
    )

    state_test(pre=pre, post={caller: Account(storage=storage)}, tx=tx)


@pytest.mark.pre_alloc_mutable
def test_vouch_serves_every_caller(
    state_test: StateTestFiller,
    pre: Alloc,
) -> None:
    """
    Test that a vouch is not consumed by a recovery: until the signer clears
    it, every call with the same input returns the signer, whoever makes it.
    """
    signer = pre.fund_eoa(code=VOUCH_CODE)
    slot = vouch_slot(signed_input(signer))

    other_storage = Storage()
    other_caller = pre.deploy_contract(
        LOAD_INPUT + store_recovery(other_storage, signer, label="other"),
        storage=other_storage.canary(),
    )

    storage = Storage()
    caller = pre.deploy_contract(
        LOAD_INPUT
        + Op.POP(write_vouch(signer, slot))
        + store_recovery(storage, signer, label="first")
        + store_recovery(storage, signer, label="second")
        + Op.SSTORE(
            storage.store_next(1, "other_caller"),
            Op.CALL(
                gas=Op.GAS,
                address=other_caller,
                args_offset=0,
                args_size=INPUT_SIZE,
            ),
        ),
        storage=storage.canary(),
    )

    tx = Transaction(
        to=caller, data=signed_input(signer), sender=pre.fund_eoa()
    )

    state_test(
        pre=pre,
        post={
            caller: Account(storage=storage),
            other_caller: Account(storage=other_storage),
        },
        tx=tx,
    )


@pytest.mark.pre_alloc_mutable
def test_vouch_ends_with_transaction(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
) -> None:
    """
    Test that a vouch does not reach the next transaction of the same
    block.
    """
    signer = pre.fund_eoa(code=VOUCH_CODE)
    slot = vouch_slot(signed_input(signer))
    sender = pre.fund_eoa()

    vouching_storage = Storage()
    vouching_caller = pre.deploy_contract(
        LOAD_INPUT
        + Op.POP(write_vouch(signer, slot))
        + store_recovery(vouching_storage, signer, label="vouched"),
        storage=vouching_storage.canary(),
    )
    later_storage = Storage()
    later_caller = pre.deploy_contract(
        LOAD_INPUT + store_recovery(later_storage, SENTINEL, label="later"),
        storage=later_storage.canary(),
    )

    blockchain_test(
        pre=pre,
        blocks=[
            Block(
                txs=[
                    Transaction(
                        to=to, data=signed_input(signer), sender=sender
                    )
                    for to in (vouching_caller, later_caller)
                ]
            )
        ],
        post={
            vouching_caller: Account(storage=vouching_storage),
            later_caller: Account(storage=later_storage),
        },
    )


@pytest.mark.pre_alloc_mutable
def test_vouch_ends_with_frame(
    state_test: StateTestFiller,
    pre: Alloc,
) -> None:
    """
    Test that a vouch written in one frame of a frame transaction does not
    reach the next frame.
    """
    signer = pre.fund_eoa(code=VOUCH_CODE)
    slot = vouch_slot(signed_input(signer))
    sender = pre.fund_eoa()

    vouching_storage = Storage()
    vouching_probe = pre.deploy_contract(
        LOAD_INPUT
        + Op.POP(write_vouch(signer, slot))
        + store_recovery(vouching_storage, signer, label="vouched"),
        storage=vouching_storage.canary(),
    )
    later_storage = Storage()
    later_probe = pre.deploy_contract(
        LOAD_INPUT + store_recovery(later_storage, SENTINEL, label="later"),
        storage=later_storage.canary(),
    )

    tx = Transaction(
        sender=sender,
        frames=[
            Frame.proof(sender),
            Frame.verify(),
            Frame.default(target=vouching_probe, data=signed_input(signer)),
            Frame.default(target=later_probe, data=signed_input(signer)),
        ],
    )

    state_test(
        pre=pre,
        post={
            vouching_probe: Account(storage=vouching_storage),
            later_probe: Account(storage=later_storage),
        },
        tx=tx,
    )


@pytest.mark.pre_alloc_mutable
def test_frame_sender_vouches_in_sender_frame(
    state_test: StateTestFiller,
    pre: Alloc,
) -> None:
    """
    Test that the sender of a frame transaction can vouch for its own
    signature: a `SENDER` frame that targets the sender runs the sender's
    code, called by the sender, in a frame that is not static.
    """
    # A sender with a key and code. It approves when the entry point calls
    # it. When it calls itself, it vouches for the input and has the probe
    # named after the input recover it.
    vouch_key = Op.SHA3(0, 32 + INPUT_SIZE)
    sender_storage = Storage()
    sender = pre.fund_eoa(
        code=Conditional(
            condition=Op.EQ(Op.CALLER, Op.ADDRESS),
            if_true=Op.MSTORE(0, Spec.VOUCH_PREFIX)
            + Op.CALLDATACOPY(32, 0, INPUT_SIZE)
            + Op.TSTORE(vouch_key, 1)
            + Op.SSTORE(
                sender_storage.store_next(1, "probe_call"),
                Op.CALL(
                    gas=Op.GAS,
                    address=Op.CALLDATALOAD(INPUT_SIZE),
                    args_offset=32,
                    args_size=INPUT_SIZE,
                ),
            ),
            if_false=APPROVE_ALL,
        )
    )
    probe_storage = Storage()
    probe = pre.deploy_contract(
        LOAD_INPUT + store_recovery(probe_storage, sender, label="vouched"),
        storage=probe_storage.canary(),
    )

    tx = Transaction(
        sender=sender,
        frames=[
            Frame.verify(),
            Frame.sender(
                data=bytes(signed_input(sender))
                + Hash(probe, left_padding=True)
            ),
        ],
    )

    state_test(
        pre=pre,
        post={
            probe: Account(storage=probe_storage),
            sender: Account(storage=sender_storage),
        },
        tx=tx,
    )


@pytest.mark.parametrize(
    "vouch_in_earlier_frame",
    [
        pytest.param(False, id="verify-frame-only"),
        pytest.param(True, id="vouched-in-earlier-frame"),
    ],
)
@pytest.mark.parametrize(
    "owner_permitted",
    [
        # Shows that only the missing vouch invalidates the other case.
        pytest.param(True, id="delegated-owner"),
        pytest.param(
            False,
            id="owner-with-code",
            marks=[pytest.mark.pre_alloc_mutable, pytest.mark.exception_test],
        ),
    ],
)
def test_verify_frame_cannot_vouch(
    state_test: StateTestFiller,
    pre: Alloc,
    owner_permitted: bool,
    vouch_in_earlier_frame: bool,
) -> None:
    """
    Test that a `VERIFY` frame cannot recover an owner with code through a
    vouch: the frame is static, so the owner cannot write one in it, and a
    vouch written in an earlier frame is gone when it starts.
    """
    if owner_permitted:
        owner = pre.fund_eoa(delegation=pre.deploy_contract(VOUCH_CODE))
    else:
        owner = pre.fund_eoa(code=VOUCH_CODE)
    slot = vouch_slot(signed_input(owner))

    # The write halts in a static frame and burns the gas it was given, so
    # it gets a fixed amount and leaves the rest for the recovery.
    sender = pre.deploy_contract(
        LOAD_INPUT
        + Op.POP(write_vouch(owner, slot, gas=VOUCH_CALL_GAS))
        + Op.MSTORE(OUTPUT_OFFSET, SENTINEL)
        + Op.POP(recover())
        + Conditional(
            condition=Op.EQ(Op.MLOAD(OUTPUT_OFFSET), owner),
            if_true=APPROVE_ALL,
            if_false=Op.REVERT(0, 0),
        ),
        balance=10**18,
    )

    post = {sender: Account(nonce=2 if owner_permitted else 1)}
    frames = [Frame.verify(data=signed_input(owner))]
    voucher_storage = Storage()
    if vouch_in_earlier_frame:
        voucher = pre.deploy_contract(
            Op.SSTORE(
                voucher_storage.store_next(1, "vouch_call"),
                write_vouch(owner, slot),
            )
        )
        frames.insert(0, Frame.default(target=voucher))
        # An invalid transaction leaves no state to show the write.
        if owner_permitted:
            post[voucher] = Account(storage=voucher_storage)

    tx = Transaction(
        sender=sender,
        nonce=1,
        frames=frames,
        error=(
            None
            if owner_permitted
            else TransactionException.TYPE_6_INVALID_FRAME_EXECUTION
        ),
    )

    state_test(pre=pre, post=post, tx=tx)


@pytest.mark.parametrize(
    "gas,call_succeeds",
    [
        pytest.param("warm-plus-one", True, id="one-spare"),
        pytest.param("warm", True, id="exact"),
        pytest.param("warm-minus-one", False, id="minus-one"),
        # What a caller forwarding the fee of a failed recovery passes.
        pytest.param("base", False, id="base-fee"),
    ],
)
@pytest.mark.parametrize(
    "vouched",
    [
        pytest.param(True, id="vouched"),
        pytest.param(False, id="unvouched"),
    ],
)
@pytest.mark.pre_alloc_mutable
@pytest.mark.with_all_call_opcodes
def test_vouch_lookup_gas_boundary(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    call_opcode: Op,
    vouched: bool,
    gas: str,
    call_succeeds: bool,
) -> None:
    """
    Test that looking up a vouch is free: a recovery of a signer with code
    needs exactly the gas of a warm code check whether or not the signer
    vouches, and a call forwarding only the base fee still runs out.
    """
    signer = pre.fund_eoa(code=VOUCH_CODE)
    slot = vouch_slot(signed_input(signer))

    # Calling the signer to write the key, zero or not, warms it.
    warm_gas = fork.ecrecover_gas(recovered=True, address_warm=True)
    if gas == "warm-plus-one":
        call_gas = warm_gas + 1
    elif gas == "warm":
        call_gas = warm_gas
    elif gas == "warm-minus-one":
        call_gas = warm_gas - 1
    elif gas == "base":
        call_gas = fork.ecrecover_gas(recovered=False, address_warm=True)
    else:
        raise ValueError(f"unknown gas: {gas}")

    storage = Storage()
    caller = pre.deploy_contract(
        LOAD_INPUT
        + Op.POP(write_vouch(signer, slot, value=int(vouched)))
        + store_metered_recovery(
            storage,
            fork,
            signer if vouched and call_succeeds else SENTINEL,
            gas_consumed=warm_gas if call_succeeds else call_gas,
            label="recovery",
            success=call_succeeds,
            call_opcode=call_opcode,
            gas=call_gas,
        ),
        storage=storage.canary(),
    )

    tx = Transaction(
        to=caller, data=signed_input(signer), sender=pre.fund_eoa()
    )

    state_test(pre=pre, post={caller: Account(storage=storage)}, tx=tx)


@pytest.mark.parametrize(
    "slot_read_before",
    [
        pytest.param(False, id="lookup-only"),
        # Shows the measurement tells a warm key from a cold one.
        pytest.param(True, id="sload-before"),
    ],
)
@pytest.mark.pre_alloc_mutable
def test_vouch_lookup_leaves_storage_key_cold(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    slot_read_before: bool,
) -> None:
    """
    Test that looking up a vouch does not warm the signer's storage key of
    the same number: the signer's first `SLOAD` of it afterwards is cold.
    """
    # The signer writes the transient key in its first two call data words
    # and stores what an `SLOAD` of the key in the third costs.
    sload = Op.SLOAD(Op.CALLDATALOAD(64))
    cold_sload = Op.SLOAD.with_metadata(key_warm=False)
    warm_sload = Op.SLOAD.with_metadata(key_warm=True)
    signer_storage = Storage()
    gas_slot = signer_storage.store_next(
        (warm_sload if slot_read_before else cold_sload).gas_cost(fork),
        "sload_gas",
    )
    signer = pre.fund_eoa(
        code=Op.TSTORE(Op.CALLDATALOAD(0), Op.CALLDATALOAD(32))
        + CodeGasMeasure(
            code=sload,
            overhead_cost=sload.gas_cost(fork) - cold_sload.gas_cost(fork),
            extra_stack_items=1,
            sstore_key=gas_slot,
        )
    )
    slot = vouch_slot(signed_input(signer))
    assert slot != gas_slot

    def call_signer(sload_key: int) -> Bytecode:
        return (
            Op.MSTORE(VOUCH_ARGS_OFFSET, slot)
            + Op.MSTORE(VOUCH_ARGS_OFFSET + 32, 1)
            + Op.MSTORE(VOUCH_ARGS_OFFSET + 64, sload_key)
            + Op.POP(
                Op.CALL(
                    gas=Op.GAS,
                    address=signer,
                    args_offset=VOUCH_ARGS_OFFSET,
                    args_size=VOUCH_ARGS_SIZE + 32,
                )
            )
        )

    storage = Storage()
    caller = pre.deploy_contract(
        LOAD_INPUT
        + call_signer(slot if slot_read_before else slot ^ 1)
        + store_recovery(storage, signer, label="vouched")
        + call_signer(slot),
        storage=storage.canary(),
    )

    tx = Transaction(
        to=caller, data=signed_input(signer), sender=pre.fund_eoa()
    )

    state_test(
        pre=pre,
        post={
            caller: Account(storage=storage),
            signer: Account(storage=signer_storage),
        },
        tx=tx,
    )


@pytest.mark.pre_alloc_mutable
def test_vouch_lookup_not_in_block_access_list(
    state_test: StateTestFiller,
    pre: Alloc,
) -> None:
    """
    Test that a vouched recovery adds no storage read for the vouch key to
    the signer's entry in the block access list.
    """
    signer = pre.fund_eoa(code=VOUCH_CODE)
    slot = vouch_slot(signed_input(signer))

    storage = Storage()
    caller = pre.deploy_contract(
        LOAD_INPUT
        + Op.POP(write_vouch(signer, slot))
        + store_recovery(storage, signer, label="vouched"),
        storage=storage.canary(),
    )

    tx = Transaction(
        to=caller, data=signed_input(signer), sender=pre.fund_eoa()
    )

    state_test(
        pre=pre,
        post={caller: Account(storage=storage)},
        tx=tx,
        expected_block_access_list=BlockAccessListExpectation(
            account_expectations={signer: BalAccountExpectation.empty()}
        ),
    )


@pytest.mark.parametrize(
    "failure",
    [
        *(pytest.param(name, id=name) for name in REJECTED_INPUTS),
        pytest.param("zero-r", id="zero-r"),
        pytest.param("s-at-group-order", id="s-at-group-order"),
        pytest.param("r-off-curve", id="r-off-curve"),
    ],
)
# Giving an account code is a pre-state only a filled test can hold.
@pytest.mark.pre_alloc_mutable
@pytest.mark.with_all_call_opcodes
def test_vouch_for_failed_recovery(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    call_opcode: Op,
    failure: str,
) -> None:
    """
    Test that a vouch cannot stand in for a recovery: an input whose
    recovery fails returns empty output for the base fee alone, although
    the caller and every account the input could be recovered to hold its
    vouch key.
    """
    vouchers: tuple[Address, ...]
    if failure in REJECTED_INPUTS:
        # Loosening the failed check could recover any of the vouchers.
        failing, vouchers = rejected_input(pre, failure, code=VOUCH_CODE)
    else:
        signer = pre.fund_eoa(code=VOUCH_CODE)
        vouchers = (signer,)
        signed = signed_input(signer)
        if failure == "zero-r":
            failing = replace(signed, r=0)
        elif failure == "s-at-group-order":
            failing = replace(signed, s=SECP256K1N)
        elif failure == "r-off-curve":
            # No curve point has the x-coordinate 5, so the range checks
            # pass and the recovery itself fails.
            failing = replace(signed, r=5)
        else:
            raise ValueError(f"unknown failure: {failure}")
    slot = vouch_slot(failing)

    storage = Storage()
    vouches = Bytecode()
    for voucher in vouchers:
        vouches += Op.SSTORE(
            storage.store_next(1, f"vouch_call_{voucher}"),
            write_vouch(voucher, slot),
        )
    caller = pre.deploy_contract(
        LOAD_INPUT
        + vouches
        + Op.TSTORE(slot, 1)
        + store_recovery(
            storage,
            SENTINEL,
            label="failed",
            call_opcode=call_opcode,
            gas=fork.ecrecover_gas(recovered=False, address_warm=True),
        )
        + Op.SSTORE(
            storage.store_next(0, "returndatasize"), Op.RETURNDATASIZE
        ),
        storage=storage.canary(),
    )

    tx = Transaction(to=caller, data=failing, sender=pre.fund_eoa())

    state_test(pre=pre, post={caller: Account(storage=storage)}, tx=tx)


def test_permitted_signer_ignores_vouch(
    state_test: StateTestFiller,
    pre: Alloc,
) -> None:
    """
    Test that a signer with a delegation designation is returned whatever
    its vouch key holds.
    """
    signer = pre.fund_eoa(delegation=pre.deploy_contract(VOUCH_CODE))
    slot = vouch_slot(signed_input(signer))

    storage = Storage()
    caller = pre.deploy_contract(
        LOAD_INPUT
        + store_recovery(storage, signer, label="never_written")
        + Op.SSTORE(
            storage.store_next(1, "vouch_call"), write_vouch(signer, slot)
        )
        + store_recovery(storage, signer, label="vouched")
        + Op.POP(write_vouch(signer, slot, value=0))
        + store_recovery(storage, signer, label="cleared"),
        storage=storage.canary(),
    )

    tx = Transaction(
        to=caller, data=signed_input(signer), sender=pre.fund_eoa()
    )

    state_test(pre=pre, post={caller: Account(storage=storage)}, tx=tx)


# Memory layout of the multisig: the four words it hashes into the digest
# it expects signed, the ecrecover input, then the output word.
MULTISIG_PREIMAGE_SIZE = 128
MULTISIG_INPUT_OFFSET = MULTISIG_PREIMAGE_SIZE
MULTISIG_OUTPUT_OFFSET = MULTISIG_INPUT_OFFSET + INPUT_SIZE
SIGNATURE_SIZE = 96


def multisig_code(owners: list[EOA]) -> Bytecode:
    """
    Return the code of a multisig with a fixed owner list and no way to
    change it. Called with a recipient, an amount and one `(v, r, s)` per
    owner, in order, over the hash of its address, its nonce, the recipient
    and the amount, it pays the recipient if ecrecover returns each owner
    for its signature, and reverts otherwise.
    """
    code = (
        Op.MSTORE(0, Op.ADDRESS)
        + Op.MSTORE(32, Op.SLOAD(0))
        + Op.CALLDATACOPY(64, 0, 64)
        + Op.MSTORE(MULTISIG_INPUT_OFFSET, Op.SHA3(0, MULTISIG_PREIMAGE_SIZE))
    )
    for index, owner in enumerate(owners):
        code += (
            Op.CALLDATACOPY(
                MULTISIG_INPUT_OFFSET + 32,
                64 + index * SIGNATURE_SIZE,
                SIGNATURE_SIZE,
            )
            + Op.MSTORE(MULTISIG_OUTPUT_OFFSET, 0)
            + Op.POP(
                Op.STATICCALL(
                    gas=Op.GAS,
                    address=Spec.ECRECOVER,
                    args_offset=MULTISIG_INPUT_OFFSET,
                    args_size=INPUT_SIZE,
                    ret_offset=MULTISIG_OUTPUT_OFFSET,
                    ret_size=32,
                )
            )
            + Conditional(
                condition=Op.EQ(Op.MLOAD(MULTISIG_OUTPUT_OFFSET), owner),
                if_false=Op.REVERT(0, 0),
            )
        )
    return (
        code
        + Op.SSTORE(0, Op.ADD(Op.SLOAD(0), 1))
        + Op.POP(
            Op.CALL(
                gas=Op.GAS,
                address=Op.CALLDATALOAD(0),
                value=Op.CALLDATALOAD(32),
            )
        )
    )


def wallet_code(guardian: EOA) -> Bytecode:
    """
    Return the code of a migrated owner's wallet. Called by its guardian,
    which stands in for the wallet's own authorization, with an ecrecover
    input, a target and call data for the target, it vouches for the input,
    calls the target and clears the vouch. It derives the vouch key itself.
    """
    target_data_offset = INPUT_SIZE + 32
    target_data_size = Op.SUB(Op.CALLDATASIZE, target_data_offset)
    vouch_key = Op.SHA3(0, 32 + INPUT_SIZE)
    return (
        Conditional(
            condition=Op.EQ(Op.CALLER, guardian),
            if_false=Op.REVERT(0, 0),
        )
        + Op.MSTORE(0, Spec.VOUCH_PREFIX)
        + Op.CALLDATACOPY(32, 0, INPUT_SIZE)
        + Op.TSTORE(vouch_key, 1)
        + Op.CALLDATACOPY(
            target_data_offset, target_data_offset, target_data_size
        )
        + Conditional(
            condition=Op.CALL(
                gas=Op.GAS,
                address=Op.CALLDATALOAD(INPUT_SIZE),
                args_offset=target_data_offset,
                args_size=target_data_size,
            ),
            if_false=Op.REVERT(0, 0),
        )
        + Op.TSTORE(vouch_key, 0)
    )


@pytest.mark.parametrize(
    "owner_migrated,through_wallet,paid",
    [
        pytest.param(False, False, True, id="unmigrated"),
        pytest.param(
            True,
            False,
            False,
            id="migrated-unvouched",
            marks=pytest.mark.pre_alloc_mutable,
        ),
        pytest.param(
            True,
            True,
            True,
            id="migrated-vouched",
            marks=pytest.mark.pre_alloc_mutable,
        ),
    ],
)
def test_fixed_owner_multisig(
    state_test: StateTestFiller,
    pre: Alloc,
    owner_migrated: bool,
    through_wallet: bool,
    paid: bool,
) -> None:
    """
    Test the contract that vouching is meant for: a multisig with a fixed
    owner list accepts a migrated owner's signature only when the call
    comes through the owner's wallet, which vouches for the signature
    under its own authorization.
    """
    guardian = pre.fund_eoa()
    stranger = pre.fund_eoa()
    if owner_migrated:
        migrating_owner = pre.fund_eoa(code=wallet_code(guardian))
    else:
        migrating_owner = pre.fund_eoa()
    owners = [migrating_owner, pre.fund_eoa()]

    balance = 10**18
    amount = 10**17
    multisig = pre.deploy_contract(multisig_code(owners), balance=balance)
    recipient = pre.fund_eoa(amount=0)

    digest = Bytes(
        Hash(multisig, left_padding=True)
        + Hash(0)
        + Hash(recipient, left_padding=True)
        + Hash(amount)
    ).keccak256()
    signatures = [
        EcrecoverInput(int.from_bytes(digest), *owner.sign_digest(digest))
        for owner in owners
    ]
    multisig_data = (
        Hash(recipient, left_padding=True)
        + Hash(amount)
        + b"".join(bytes(signature)[32:] for signature in signatures)
    )

    if through_wallet:
        tx = Transaction(
            to=migrating_owner,
            data=bytes(signatures[0])
            + Hash(multisig, left_padding=True)
            + multisig_data,
            sender=guardian,
        )
    else:
        tx = Transaction(to=multisig, data=multisig_data, sender=stranger)

    state_test(
        pre=pre,
        post={
            multisig: Account(
                storage={0: 1} if paid else {},
                balance=balance - amount if paid else balance,
            ),
            recipient: (
                Account(balance=amount) if paid else Account.NONEXISTENT
            ),
        },
        tx=tx,
    )
