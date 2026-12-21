"""
Tests of keyed accounts: accounts whose ECDSA-disabled delegation names
the EIP-8141 default account, so that the default code authenticates them
against a key in their storage, and of the set-key operation that makes
them.
"""

from typing import Any, Dict, List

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
    Conditional,
    DelegationDesignation,
    Fork,
    Frame,
    FrameFlag,
    FrameOutcome,
    Hash,
    Op,
    StateTestFiller,
    Storage,
    Transaction,
    TransactionException,
    compute_create2_address,
)

from ..eip8141_frame_transactions.proof_helpers import LEANSPHINCS_KEY
from ..eip8141_frame_transactions.spec import Spec as FrameSpec
from ..eip8141_frame_transactions.spec import ref_spec_8141

REFERENCE_SPEC_GIT_PATH = ref_spec_8141.git_path
REFERENCE_SPEC_VERSION = ref_spec_8141.version

pytestmark = [
    pytest.mark.valid_from("EIP7851"),
    # A live network sets a delegation only through an authorization,
    # which cannot write the ECDSA-disabled designation.
    pytest.mark.execute(
        pytest.mark.skip(reason="Requires an ECDSA-disabled pre-state")
    ),
]

INVALID_EXECUTION = TransactionException.TYPE_6_INVALID_FRAME_EXECUTION

KEYED = DelegationDesignation.ECDSA_DISABLED.designate(
    FrameSpec.DEFAULT_ACCOUNT
)
"""The code of a keyed account."""

RECORDS_ITS_RUN = Op.SSTORE(1, 1) + Op.STOP
"""Code that stores 1 in slot 1, so the post-state shows that it ran."""

BUDGET = 200_000
"""Gas for a frame whose cost a test does not drive."""

CONTRACT_VERIFIER_GAS = 20_000
"""Execution budget of a proof frame under a contract verifier."""

KEY_LENGTHS = [32, 43, 44, 64]
"""
Key lengths at the claim bounds and around the longest key whose stored
form, behind the verifier and the length byte, fits two words.
"""


def make_key(length: int, seed: int = 1) -> Bytes:
    """Return a key of `length` bytes, each `seed`."""
    return Bytes(bytes([seed]) * length)


def key_words(verifier: Address, key: bytes) -> List[Hash]:
    """
    Return the words that store `verifier || k || key` from `KEY_SLOT` on,
    right-padded with zero bytes.
    """
    packed = bytes(verifier) + bytes([len(key)]) + bytes(key)
    packed += bytes(-len(packed) % 32)
    return [Hash(packed[i : i + 32]) for i in range(0, len(packed), 32)]


def key_storage(words: List[Hash]) -> Dict[int, Hash]:
    """Return `words` as storage, from `KEY_SLOT` on."""
    return {
        FrameSpec.KEY_SLOT + index: word for index, word in enumerate(words)
    }


def keyed_account(
    pre: Alloc,
    words: List[Hash],
    designation: DelegationDesignation = DelegationDesignation.ECDSA_DISABLED,
) -> EOA:
    """
    Return a keyed account holding `words` from `KEY_SLOT` on, or, with
    another `designation`, an account delegated by it to the default
    account.
    """
    storage = Storage()
    for slot, word in key_storage(words).items():
        storage[slot] = word
    return pre.fund_eoa(
        delegation=FrameSpec.DEFAULT_ACCOUNT,
        delegation_designation=designation,
        storage=storage,
    )


def key_proof(
    verifier: Address, key: bytes, *, msg_length: int = 32, **overrides: Any
) -> Frame:
    """
    Return a proof frame claiming `key` over the signature hash of
    `msg_length` bytes under `verifier`, a contract that accepts every
    proof.
    """
    overrides.setdefault("gas_limit", CONTRACT_VERIFIER_GAS)
    return Frame.proof(
        key=key,
        msg_length=msg_length,
        proof=b"",
        target=verifier,
        **overrides,
    )


def key_reads(fork: Fork, words: int, *, warm: bool) -> int:
    """Return the gas of reading `words` words of a key."""
    return words * Op.SLOAD.with_metadata(key_warm=warm).gas_cost(fork)


def key_writes(
    fork: Fork, current: List[Hash], new: List[Hash], *, warm: int
) -> Dict[str, int]:
    """
    Return the execution gas, state gas and refund of storing `new` over
    the words `current`, the first `warm` of which are warm.
    """
    execution = 0
    state = 0
    refund = 0
    for index, word in enumerate(new):
        before = int.from_bytes(current[index]) if index < len(current) else 0
        store = Op.SSTORE.with_metadata(
            key_warm=index < warm,
            original_value=before,
            current_value=before,
            new_value=int.from_bytes(word),
        )
        execution += store.execution_cost(fork)
        state += store.state_cost(fork)
        refund += store.refund(fork)
    return {"execution": execution, "state": state, "refund": refund}


def set_key_data(verifier: Address, key: bytes) -> bytes:
    """Return the set-key operation's input."""
    return FrameSpec.SET_KEY_SELECTOR + verifier + key


def set_key_frame(
    data: bytes, *, execution_gas: int, state_gas: int, **overrides: Any
) -> Frame:
    """
    Return the `SENDER` frame at the sender that carries `data`, expecting
    `execution_gas` and `state_gas`, with a state budget of exactly that.
    """
    fields: Dict[str, Any] = {
        "data": data,
        "logs": [],
        "execution_gas": execution_gas,
        "state_gas_used": state_gas,
        "gas_limit": BUDGET,
        "state_gas_limit": state_gas,
    }
    fields.update(overrides)
    return Frame.sender(**fields)


def first_key_gas(
    fork: Fork, words: List[Hash], *, sender_exists: bool = True
) -> Dict[str, int]:
    """
    Return the execution and state gas of the set-key operation that
    stores `words` for an account without code: the indicator's write,
    then the words, each in a cold slot.
    """
    costs = fork.gas_costs()
    writes = key_writes(fork, [], words, warm=0)
    state = costs.AUTH_BASE + writes["state"]
    if not sender_exists:
        state += costs.NEW_ACCOUNT
    return {
        "execution_gas": costs.OPCODE_SETSELFDELEGATE_WRITE
        + writes["execution"],
        "state_gas": state,
    }


@pytest.mark.parametrize("msg_length", [32, 40])
@pytest.mark.parametrize("key_length", KEY_LENGTHS)
def test_approves_on_a_proof_of_the_stored_key(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    key_length: int,
    msg_length: int,
) -> None:
    """
    Approve a keyed account's `VERIFY` frame on a proof of the key in its
    storage, over the signature hash of either length, for the cold reads
    of the two or three words the key is stored in.
    """
    verifier = pre.deploy_contract(code=Op.STOP)
    key = make_key(key_length)
    words = key_words(verifier, key)
    account = keyed_account(pre, words)
    recorder = pre.deploy_contract(code=RECORDS_ITS_RUN)
    tx = Transaction(
        sender=account,
        frames=[
            key_proof(verifier, key, msg_length=msg_length),
            Frame.verify(
                execution_gas=key_reads(fork, len(words), warm=False)
            ),
            Frame.sender(
                target=recorder,
                code=RECORDS_ITS_RUN,
                gas_limit=BUDGET,
                state_gas_limit=BUDGET,
            ),
        ],
    ).resolve_frames(fork, pin_total_gas=False)
    state_test(
        pre=pre,
        tx=tx,
        post={
            account: Account(code=KEYED, storage=key_storage(words), nonce=2),
            recorder: Account(storage={1: 1}),
        },
    )


@pytest.mark.exception_test
@pytest.mark.parametrize(
    "shape",
    [
        "no_proof",
        "ecdsa_key",
        "other_key",
        "shorter_key",
        "other_verifier",
        "other_msg",
        "verify_data",
        "no_key_stored",
        "stored_length_31",
        "stored_length_65",
    ],
)
def test_rejects_without_a_proof_of_the_stored_key(
    state_test: StateTestFiller, pre: Alloc, shape: str
) -> None:
    """
    Reject a keyed account's transaction unless a proof frame proves the
    key in its storage, under the verifier its storage names: its ECDSA
    key is off, and a key stored with a length outside the claim bounds,
    or no key at all, can never be proven.
    """
    verifier = pre.deploy_contract(code=Op.STOP)
    key = make_key(40)
    words = key_words(verifier, key)
    proofs: List[Frame] = [key_proof(verifier, key)]
    verify_data = b""
    prove_sender = True
    if shape == "no_proof":
        proofs = []
        prove_sender = False
    elif shape == "ecdsa_key":
        proofs = []
    elif shape == "other_key":
        proofs = [key_proof(verifier, make_key(40, seed=2))]
    elif shape == "shorter_key":
        proofs = [key_proof(verifier, key[:-1])]
    elif shape == "other_verifier":
        proofs = [key_proof(pre.deploy_contract(code=Op.STOP), key)]
    elif shape == "other_msg":
        proofs = [
            Frame.proof(
                key=key,
                msg=b"\x01" * 32,
                proof=b"",
                target=verifier,
                gas_limit=CONTRACT_VERIFIER_GAS,
            )
        ]
    elif shape == "verify_data":
        verify_data = b"\x00"
    elif shape == "no_key_stored":
        words = []
    elif shape in ("stored_length_31", "stored_length_65"):
        # The length byte is out of bounds, whatever the words around it.
        length = 31 if shape == "stored_length_31" else 65
        packed = bytearray(b"".join(words))
        packed[len(verifier)] = length
        words = [Hash(bytes(packed[0:32])), Hash(bytes(packed[32:64]))]
    else:
        raise ValueError(shape)
    account = keyed_account(pre, words)
    recorder = pre.deploy_contract(code=RECORDS_ITS_RUN)
    tx = Transaction(
        sender=account,
        frames=[
            *proofs,
            Frame.verify(data=verify_data),
            Frame.sender(target=recorder),
        ],
        prove_sender=prove_sender,
        error=INVALID_EXECUTION,
    )
    state_test(
        pre=pre,
        tx=tx,
        post={
            account: Account(code=KEYED, storage=key_storage(words), nonce=1),
            recorder: Account(storage={}),
        },
    )


@pytest.mark.parametrize(
    "budget",
    [
        "exact",
        pytest.param("one_short", marks=pytest.mark.exception_test),
    ],
)
@pytest.mark.parametrize("key_length", [43, 44])
def test_key_read_runs_out_of_gas(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    key_length: int,
    budget: str,
) -> None:
    """
    Halt a keyed account's `VERIFY` frame, invalidating the transaction,
    when its budget cannot cover the reads of the words its key is
    stored in: two words for the shorter of the two keys, three for the
    longer.
    """
    verifier = pre.deploy_contract(code=Op.STOP)
    key = make_key(key_length)
    words = key_words(verifier, key)
    account = keyed_account(pre, words)
    delta = 0 if budget == "exact" else -1
    tx = Transaction(
        sender=account,
        frames=[
            key_proof(verifier, key),
            Frame.verify(
                execution_gas=key_reads(fork, len(words), warm=False),
                gas_limit_delta=delta,
            ),
        ],
        error=INVALID_EXECUTION if delta else None,
    ).resolve_frames(fork, pin_total_gas=False)
    state_test(
        pre=pre,
        tx=tx,
        post={account: Account(nonce=2 if delta == 0 else 1)},
    )


@pytest.mark.parametrize("operation", ["set_delegate", "set_key"])
@pytest.mark.parametrize("key_length", [43, 44])
def test_operation_key_read_runs_out_of_gas(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    key_length: int,
    operation: str,
) -> None:
    """
    Halt a keyed account's set-delegate or set-key frame one gas short of
    reading its key, consuming the frame's execution budget, while the
    transaction stays valid.
    """
    verifier = pre.deploy_contract(code=Op.STOP)
    key = make_key(key_length)
    words = key_words(verifier, key)
    account = keyed_account(pre, words)
    if operation == "set_delegate":
        wallet = pre.deploy_contract(code=Op.STOP)
        data = FrameSpec.SET_DELEGATE_SELECTOR + wallet
    elif operation == "set_key":
        data = set_key_data(verifier, key)
    else:
        raise ValueError(operation)
    tx = Transaction(
        sender=account,
        frames=[
            key_proof(verifier, key),
            Frame.verify(
                execution_gas=key_reads(fork, len(words), warm=False)
            ),
            # The words the `VERIFY` frame read are warm.
            Frame.sender(
                data=data,
                logs=[],
                execution_gas=key_reads(fork, len(words), warm=True),
                gas_limit_delta=-1,
                state_gas_limit=0,
                state_gas_used=0,
                outcome=FrameOutcome.HALT,
            ),
        ],
    ).resolve_frames(fork, pin_total_gas=False)
    state_test(
        pre=pre,
        tx=tx,
        post={
            account: Account(code=KEYED, storage=key_storage(words), nonce=2)
        },
    )


@pytest.mark.parametrize("sender", ["exists", "does_not_exist"])
@pytest.mark.parametrize("key_length", KEY_LENGTHS)
def test_set_key_makes_an_account_keyed(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    key_length: int,
    sender: str,
) -> None:
    """
    Make an account without code a keyed account: write the indicator as
    the set-delegate operation writes its own, then store the verifier
    and the key in two or three cold slots.
    """
    verifier = pre.deploy_contract(code=Op.STOP)
    key = make_key(key_length)
    words = key_words(verifier, key)
    if sender == "exists":
        account = pre.fund_eoa()
        tx = Transaction(
            sender=account,
            frames=[
                Frame.proof(account),
                key_proof(verifier, key),
                Frame.verify(),
                set_key_frame(
                    set_key_data(verifier, key), **first_key_gas(fork, words)
                ),
            ],
        ).resolve_frames(fork, pin_total_gas=False)
    elif sender == "does_not_exist":
        # Payment is approved after the operation, so the sender does not
        # exist when it runs, and the payer's approval creates it.
        account = pre.fund_eoa(amount=0)
        payer = pre.fund_eoa()
        tx = Transaction(
            sender=account,
            frames=[
                Frame.proof(account),
                key_proof(verifier, key),
                Frame.proof(payer),
                Frame.verify(flags=FrameFlag.APPROVE_EXECUTION),
                set_key_frame(
                    set_key_data(verifier, key),
                    **first_key_gas(fork, words, sender_exists=False),
                ),
                Frame.verify(
                    flags=FrameFlag.APPROVE_PAYMENT,
                    target=payer,
                    state_gas_limit=0,
                    state_gas_used=0,
                ),
            ],
        ).resolve_frames(fork, payer=payer, pin_total_gas=False)
    else:
        raise ValueError(sender)
    state_test(
        pre=pre,
        tx=tx,
        post={
            account: Account(code=KEYED, storage=key_storage(words), nonce=1)
        },
    )


@pytest.mark.parametrize(
    "current_length,new_length",
    [
        pytest.param(32, 43, id="two_words_to_two"),
        pytest.param(43, 64, id="two_words_to_three"),
        pytest.param(64, 32, id="three_words_to_two"),
        pytest.param(64, 44, id="three_words_to_three"),
    ],
)
def test_set_key_replaces_the_key(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    current_length: int,
    new_length: int,
) -> None:
    """
    Replace a keyed account's key, under another verifier, on proofs of
    the current key and the new one. The words the `VERIFY` frame read
    are warm. A third word the new key does not use is neither read nor
    cleared.
    """
    current_verifier = pre.deploy_contract(code=Op.STOP)
    current_key = make_key(current_length)
    current = key_words(current_verifier, current_key)
    new_verifier = pre.deploy_contract(code=Op.STOP)
    new_key = make_key(new_length, seed=2)
    new = key_words(new_verifier, new_key)
    account = keyed_account(pre, current)
    writes = key_writes(fork, current, new, warm=len(current))
    tx = Transaction(
        sender=account,
        frames=[
            key_proof(current_verifier, current_key),
            key_proof(new_verifier, new_key),
            Frame.verify(
                execution_gas=key_reads(fork, len(current), warm=False)
            ),
            set_key_frame(
                set_key_data(new_verifier, new_key),
                execution_gas=key_reads(fork, len(current), warm=True)
                + writes["execution"],
                state_gas=writes["state"],
            ),
        ],
    ).resolve_frames(fork, pin_total_gas=False)
    kept = current[len(new) :]
    state_test(
        pre=pre,
        tx=tx,
        post={
            account: Account(
                code=KEYED, storage=key_storage([*new, *kept]), nonce=2
            )
        },
    )


def test_set_key_keeps_the_refund_of_a_cleared_word(
    state_test: StateTestFiller, pre: Alloc, fork: Fork
) -> None:
    """
    Keep the refund the set-key operation earns when its new key clears a
    word of the current one, as an `SSTORE` of zero over a non-zero
    original earns.
    """
    verifier = pre.deploy_contract(code=Op.STOP)
    current_key = make_key(64)
    current = key_words(verifier, current_key)
    # The new key's last 21 bytes are zero, so its third word clears the
    # current key's.
    new_key = make_key(43, seed=2) + bytes(21)
    new = key_words(verifier, new_key)
    account = keyed_account(pre, current)
    writes = key_writes(fork, current, new, warm=len(current))
    tx = Transaction(
        sender=account,
        frames=[
            key_proof(verifier, current_key),
            key_proof(verifier, new_key),
            Frame.verify(
                execution_gas=key_reads(fork, len(current), warm=False)
            ),
            set_key_frame(
                set_key_data(verifier, new_key),
                execution_gas=key_reads(fork, len(current), warm=True)
                + writes["execution"],
                state_gas=writes["state"],
            ),
        ],
    ).resolve_frames(fork, refund=writes["refund"])
    # The premise of the test: the refund lowers the gas the payer is
    # charged.
    settlement = tx.frame_settlement(fork, refund=writes["refund"])
    assert settlement.effective_refund > 0
    assert not settlement.floor_binds(after_refund=True)
    state_test(
        pre=pre,
        tx=tx,
        post={account: Account(code=KEYED, storage=key_storage(new), nonce=2)},
    )


MALFORMED_SET_KEY = [
    "key_one_byte_short",
    "key_one_byte_long",
    "selector_alone",
]
"""Set-key inputs whose length is checked before the current key is read."""


@pytest.mark.parametrize(
    "shape",
    [
        *MALFORMED_SET_KEY,
        "new_key_unproven",
        "new_key_under_another_verifier",
    ],
)
@pytest.mark.parametrize("sender", ["without_code", "keyed"])
def test_set_key_reverts(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    sender: str,
    shape: str,
) -> None:
    """
    Revert the set-key operation, writing nothing, for a key outside the
    claim bounds, before a keyed sender's current key is read, or for a
    new key that the transaction does not prove under the new verifier,
    after it is read.
    """
    verifier = pre.deploy_contract(code=Op.STOP)
    key = make_key(40)
    proofs = [key_proof(verifier, key)]
    data = set_key_data(verifier, key)
    if shape == "key_one_byte_short":
        data = set_key_data(verifier, make_key(31))
    elif shape == "key_one_byte_long":
        data = set_key_data(verifier, make_key(65))
    elif shape == "selector_alone":
        data = FrameSpec.SET_KEY_SELECTOR
    elif shape == "new_key_unproven":
        proofs = []
    elif shape == "new_key_under_another_verifier":
        proofs = [key_proof(pre.deploy_contract(code=Op.STOP), key)]
    else:
        raise ValueError(shape)

    execution_gas = 0
    if sender == "keyed":
        current_verifier = pre.deploy_contract(code=Op.STOP)
        current_key = make_key(64, seed=3)
        current = key_words(current_verifier, current_key)
        account = keyed_account(pre, current)
        sender_proofs = [key_proof(current_verifier, current_key)]
        verify = Frame.verify(
            execution_gas=key_reads(fork, len(current), warm=False)
        )
        if shape not in MALFORMED_SET_KEY:
            execution_gas = key_reads(fork, len(current), warm=True)
        after = Account(code=KEYED, storage=key_storage(current), nonce=2)
    elif sender == "without_code":
        account = pre.fund_eoa()
        sender_proofs = [Frame.proof(account)]
        verify = Frame.verify()
        after = Account(code=b"", storage={}, nonce=1)
    else:
        raise ValueError(sender)
    # No state gas: a check made after a state charge would halt the frame
    # instead of reverting it.
    reverts = set_key_frame(
        data,
        execution_gas=execution_gas,
        state_gas=0,
        outcome=FrameOutcome.REVERT,
    )
    tx = Transaction(
        sender=account,
        frames=[*sender_proofs, *proofs, verify, reverts],
    ).resolve_frames(fork, pin_total_gas=False)
    state_test(pre=pre, tx=tx, post={account: after})


@pytest.mark.parametrize("stored", ["no_key", "stored_length_65"])
@pytest.mark.parametrize("operation", ["set_key", "set_delegate"])
def test_operation_proves_the_stored_key_itself(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    operation: str,
    stored: str,
) -> None:
    """
    Revert the set-key and set-delegate operations of an account that its
    wallet approved and then moved to the default code, as no claim
    proves the key stored for it: the operations test the claim
    themselves, not the sender's approval. A stored length outside the
    claim bounds ends the key read at two words.
    """
    store = Bytecode()
    storage: Dict[int, int] = {}
    if stored == "stored_length_65":
        word = int.from_bytes(bytes(20) + bytes([65]) + bytes(11))
        store = Op.SSTORE(FrameSpec.KEY_SLOT, word)
        storage = {FrameSpec.KEY_SLOT: word}
    elif stored != "no_key":
        raise ValueError(stored)
    # Called without data, the wallet approves, and called with data, it
    # moves the account to the default code.
    wallet = pre.deploy_contract(
        code=Conditional(
            condition=Op.ISZERO(Op.CALLDATASIZE),
            if_true=Op.APPROVE(
                0, 0, FrameFlag.APPROVE_EXECUTION | FrameFlag.APPROVE_PAYMENT
            ),
            if_false=store
            + Op.SETSELFDELEGATE(FrameSpec.DEFAULT_ACCOUNT)
            + Op.STOP,
        )
    )
    account = pre.fund_eoa(
        delegation=wallet,
        delegation_designation=DelegationDesignation.ECDSA_DISABLED,
    )
    proofs: List[Frame] = []
    if operation == "set_key":
        # Only the claim under the new key is made.
        new_verifier = pre.deploy_contract(code=Op.STOP)
        new_key = make_key(40, seed=2)
        proofs = [key_proof(new_verifier, new_key)]
        data = set_key_data(new_verifier, new_key)
    elif operation == "set_delegate":
        data = FrameSpec.SET_DELEGATE_SELECTOR + pre.deploy_contract(
            code=Op.STOP
        )
    else:
        raise ValueError(operation)
    tx = Transaction(
        sender=account,
        frames=[
            *proofs,
            Frame.verify(gas_limit=BUDGET, pin_gas=False),
            Frame.sender(
                data=b"\x01",
                gas_limit=BUDGET,
                state_gas_limit=BUDGET,
                state_gas_used=store.state_cost(fork),
                pin_gas=False,
            ),
            # The wallet's write warmed `KEY_SLOT`.
            set_key_frame(
                data,
                execution_gas=key_reads(fork, 1, warm=bool(storage))
                + key_reads(fork, 1, warm=False),
                state_gas=0,
                outcome=FrameOutcome.REVERT,
            ),
        ],
        prove_sender=False,
    ).resolve_frames(fork, pin_total_gas=False)
    state_test(
        pre=pre,
        tx=tx,
        post={account: Account(code=KEYED, storage=storage, nonce=2)},
    )


def test_set_key_halts_below_its_state_cost(
    state_test: StateTestFiller, pre: Alloc, fork: Fork
) -> None:
    """
    Halt the set-key operation one state gas short of its last word,
    undoing the indicator and the words already written.
    """
    verifier = pre.deploy_contract(code=Op.STOP)
    key = make_key(64)
    words = key_words(verifier, key)
    account = pre.fund_eoa()
    gas = first_key_gas(fork, words)
    tx = Transaction(
        sender=account,
        frames=[
            Frame.proof(account),
            key_proof(verifier, key),
            Frame.verify(),
            set_key_frame(
                set_key_data(verifier, key),
                execution_gas=gas["execution_gas"],
                state_gas=0,
                state_gas_limit=gas["state_gas"] - 1,
                outcome=FrameOutcome.HALT,
            ),
        ],
    ).resolve_frames(fork, pin_total_gas=False)
    state_test(
        pre=pre,
        tx=tx,
        post={account: Account(code=b"", storage={}, nonce=1)},
    )


def test_set_key_is_undone_with_its_batch(
    state_test: StateTestFiller, pre: Alloc, fork: Fork
) -> None:
    """
    Undo the set-key operation, indicator and key, when the frame after
    it in its atomic batch reverts.
    """
    verifier = pre.deploy_contract(code=Op.STOP)
    key = make_key(64)
    words = key_words(verifier, key)
    account = pre.fund_eoa()
    reverter = pre.deploy_contract(code=Op.REVERT(0, 0))
    tx = Transaction(
        sender=account,
        frames=[
            Frame.proof(account),
            key_proof(verifier, key),
            Frame.verify(),
            *Frame.batch(
                set_key_frame(
                    set_key_data(verifier, key),
                    state_gas_used=0,
                    **first_key_gas(fork, words),
                ),
                Frame.sender(
                    target=reverter,
                    outcome=FrameOutcome.REVERT,
                    code=Op.REVERT(0, 0),
                    gas_limit=BUDGET,
                    state_gas_limit=0,
                ),
            ),
        ],
    ).resolve_frames(fork, pin_total_gas=False)
    state_test(
        pre=pre,
        tx=tx,
        post={account: Account(code=b"", storage={}, nonce=1)},
    )


@pytest.mark.parametrize(
    "proves",
    [
        "new_key",
        pytest.param("ecdsa_key", marks=pytest.mark.exception_test),
    ],
)
def test_new_key_authenticates_later_transactions(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
    fork: Fork,
    proves: str,
) -> None:
    """
    Move an account to a leanSPHINCS key and have its next transaction
    approve on a proof of that key alone. A proof of its ECDSA key, which
    the operation turned off, no longer approves.
    """
    account = pre.fund_eoa()
    public_key = LEANSPHINCS_KEY.public_key
    verifier = FrameSpec.LEANSPHINCS_VERIFIER
    words = key_words(verifier, public_key)
    set_key = Transaction(
        sender=account,
        nonce=0,
        frames=[
            Frame.proof(account),
            Frame.proof(LEANSPHINCS_KEY),
            Frame.verify(),
            set_key_frame(
                set_key_data(verifier, public_key),
                **first_key_gas(fork, words),
            ),
        ],
    ).resolve_frames(fork, pin_total_gas=False)
    recorder = pre.deploy_contract(code=RECORDS_ITS_RUN)
    if proves == "new_key":
        proof = Frame.proof(LEANSPHINCS_KEY)
        error = None
    elif proves == "ecdsa_key":
        proof = Frame.proof(account)
        error = INVALID_EXECUTION
    else:
        raise ValueError(proves)
    later = Transaction(
        sender=account,
        nonce=1,
        frames=[
            proof,
            Frame.verify(),
            Frame.sender(
                target=recorder, gas_limit=BUDGET, state_gas_limit=BUDGET
            ),
        ],
        prove_sender=False,
        error=error,
    )
    blockchain_test(
        pre=pre,
        blocks=[
            Block(txs=[set_key]),
            Block(txs=[later], exception=error),
        ],
        post={
            account: Account(
                code=KEYED,
                storage=key_storage(words),
                nonce=1 if error else 2,
            ),
            recorder: Account(storage={} if error else {1: 1}),
        },
    )


@pytest.mark.parametrize("key_length", [43, 44])
def test_set_delegate_moves_a_keyed_account_to_a_wallet(
    state_test: StateTestFiller, pre: Alloc, fork: Fork, key_length: int
) -> None:
    """
    Replace a keyed account's indicator with a delegation to a wallet,
    charging no state gas for the indicator it already has, and leave the
    key in its storage. The next frame runs the wallet.
    """
    verifier = pre.deploy_contract(code=Op.STOP)
    key = make_key(key_length)
    words = key_words(verifier, key)
    account = keyed_account(pre, words)
    wallet = pre.deploy_contract(code=RECORDS_ITS_RUN)
    reads = key_reads(fork, len(words), warm=True)
    tx = Transaction(
        sender=account,
        frames=[
            key_proof(verifier, key),
            Frame.verify(
                execution_gas=key_reads(fork, len(words), warm=False)
            ),
            Frame.sender(
                data=FrameSpec.SET_DELEGATE_SELECTOR + wallet,
                logs=[],
                execution_gas=reads
                + fork.gas_costs().OPCODE_SETSELFDELEGATE_WRITE,
                gas_limit=BUDGET,
                state_gas_limit=0,
                state_gas_used=0,
            ),
            Frame.sender(
                code=RECORDS_ITS_RUN,
                delegated=True,
                gas_limit=BUDGET,
                state_gas_limit=BUDGET,
            ),
        ],
    ).resolve_frames(fork, pin_total_gas=False)
    state_test(
        pre=pre,
        tx=tx,
        post={
            account: Account(
                code=DelegationDesignation.ECDSA_DISABLED.designate(wallet),
                storage={**key_storage(words), 1: 1},
                nonce=2,
            ),
        },
    )


@pytest.mark.parametrize(
    "shape",
    [
        "no_data",
        "another_selector",
        "default_frame",
        "another_keyed_account",
    ],
)
def test_other_frames_at_a_keyed_account_run_no_code(
    state_test: StateTestFiller, pre: Alloc, fork: Fork, shape: str
) -> None:
    """
    Return as a call to empty code, for the frame's entry access alone,
    from a frame at a keyed account that runs no operation of the default
    code. The frame does not follow the indicator, so the default account
    is neither charged nor recorded.
    """
    verifier = pre.deploy_contract(code=Op.STOP)
    key = make_key(40)
    words = key_words(verifier, key)
    account = keyed_account(pre, words)
    data = set_key_data(verifier, key)
    target: Address = account
    build = Frame.sender
    if shape == "no_data":
        data = b""
    elif shape == "another_selector":
        data = b"\xff" + data[1:]
    elif shape == "default_frame":
        build = Frame.default
    elif shape == "another_keyed_account":
        target = keyed_account(pre, words)
    else:
        raise ValueError(shape)
    tx = Transaction(
        sender=account,
        frames=[
            key_proof(verifier, key),
            Frame.verify(
                execution_gas=key_reads(fork, len(words), warm=False)
            ),
            build(
                target=target,
                data=data,
                gas_limit=BUDGET,
                state_gas_limit=BUDGET,
            ),
        ],
    ).resolve_frames(fork, pin_total_gas=False)
    post = {
        target: Account(code=KEYED, storage=key_storage(words)),
        account: Account(code=KEYED, storage=key_storage(words), nonce=2),
    }
    state_test(
        pre=pre,
        tx=tx,
        expected_block_access_list=BlockAccessListExpectation(
            account_expectations={FrameSpec.DEFAULT_ACCOUNT: None}
        ),
        post=post,
    )


@pytest.mark.exception_test
def test_proof_frame_cannot_target_a_keyed_account(
    state_test: StateTestFiller, pre: Alloc
) -> None:
    """
    Reject a transaction whose proof frame targets a keyed account: a
    verifier cannot be a delegated account.
    """
    verifier = pre.deploy_contract(code=Op.STOP)
    key = make_key(40)
    words = key_words(verifier, key)
    account = keyed_account(pre, words)
    other = keyed_account(pre, words)
    tx = Transaction(
        sender=account,
        frames=[
            key_proof(verifier, key),
            key_proof(other, key),
            Frame.verify(),
        ],
        error=INVALID_EXECUTION,
    )
    state_test(pre=pre, tx=tx, post={account: Account(nonce=1)})


def test_message_call_follows_the_indicator(
    state_test: StateTestFiller, pre: Alloc, fork: Fork
) -> None:
    """
    Run the empty code of the default account for a call to a keyed
    account, charging the delegate's access, and read the indicator's 23
    bytes as its code.
    """
    account = keyed_account(pre, [])
    code = (
        Op.SSTORE(
            0,
            Op.CALL(
                address=account,
                address_warm=False,
                delegated_address=True,
                delegated_address_warm=False,
            ),
        )
        + Op.SSTORE(1, Op.EXTCODESIZE(account, address_warm=True))
        + Op.SSTORE(2, Op.EXTCODEHASH(account, address_warm=True))
    )
    caller = pre.deploy_contract(code=code)
    sender = pre.fund_eoa()
    tx = Transaction(
        sender=sender,
        frames=[
            Frame.verify(),
            Frame.sender(
                target=caller,
                code=code,
                gas_limit=BUDGET,
                state_gas_limit_delta=0,
            ),
        ],
    ).resolve_frames(fork, pin_total_gas=False)
    state_test(
        pre=pre,
        tx=tx,
        expected_block_access_list=BlockAccessListExpectation(
            account_expectations={
                FrameSpec.DEFAULT_ACCOUNT: BalAccountExpectation.empty()
            }
        ),
        post={
            caller: Account(
                storage={0: 1, 1: len(KEYED), 2: Bytes(KEYED).keccak256()}
            ),
        },
    )


@pytest.mark.parametrize(
    "designation",
    [
        DelegationDesignation.ECDSA_DISABLED,
        pytest.param(
            DelegationDesignation.ECDSA_ENABLED,
            marks=pytest.mark.exception_test,
        ),
    ],
)
def test_only_the_ecdsa_disabled_indicator_runs_the_default_code(
    state_test: StateTestFiller,
    pre: Alloc,
    designation: DelegationDesignation,
) -> None:
    """
    Approve on the stored key only for the ECDSA-disabled delegation to
    the default account. An EIP-7702 delegation to it is followed to an
    address without code, which approves nothing.
    """
    verifier = pre.deploy_contract(code=Op.STOP)
    key = make_key(40)
    words = key_words(verifier, key)
    account = keyed_account(pre, words, designation)
    valid = designation == DelegationDesignation.ECDSA_DISABLED
    tx = Transaction(
        sender=account,
        frames=[key_proof(verifier, key), Frame.verify()],
        error=None if valid else INVALID_EXECUTION,
    )
    state_test(
        pre=pre, tx=tx, post={account: Account(nonce=2 if valid else 1)}
    )


def test_account_is_born_keyed(
    state_test: StateTestFiller, pre: Alloc, fork: Fork
) -> None:
    """
    Deploy a keyed account at its counterfactual address in its first
    transaction: its initcode stores the key and moves it to the default
    code with `SETSELFDELEGATE`, and its `VERIFY` frame then approves on a
    proof of that key.
    """
    verifier = pre.deploy_contract(code=Op.STOP)
    key = make_key(64)
    words = key_words(verifier, key)
    initcode = Bytecode()
    for slot, word in key_storage(words).items():
        initcode += Op.SSTORE(slot, int.from_bytes(word))
    initcode += Op.SETSELFDELEGATE(delegate_address=FrameSpec.DEFAULT_ACCOUNT)
    factory = fork.deterministic_factory_contract_address()
    assert factory is not None
    salt = Hash(0)
    account = compute_create2_address(factory, salt, initcode)
    pre.fund_address(account, 10**18)
    recorder = pre.deploy_contract(code=RECORDS_ITS_RUN)
    tx = Transaction(
        sender=account,
        nonce=0,
        frames=[
            key_proof(verifier, key),
            Frame.default(
                target=factory,
                data=bytes(salt) + bytes(initcode),
                gas_limit=1_000_000,
                state_gas_limit=2_000_000,
            ),
            Frame.verify(),
            Frame.sender(
                target=recorder, gas_limit=BUDGET, state_gas_limit=BUDGET
            ),
        ],
    )
    state_test(
        pre=pre,
        tx=tx,
        post={
            account: Account(code=KEYED, storage=key_storage(words), nonce=2),
            recorder: Account(storage={1: 1}),
        },
    )
