"""
Tests of the keys of an account delegated to the EIP-8141 default code,
which are rows of the Keystore, and of the set-delegate operation that moves
an account to the default code and away from it.
"""

from typing import Any, Dict, List

import pytest
from execution_testing import (
    Account,
    Address,
    Alloc,
    BalAccountExpectation,
    Block,
    BlockAccessListExpectation,
    BlockchainTestFiller,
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

from ..eip8141_frame_transactions.keystore_helpers import (
    BUDGET,
    CONTRACT_VERIFIER_GAS,
    DEFAULT_CODE_DELEGATION,
    full_row,
    fund_default_code_account,
    key_id,
    key_proof,
    make_key,
    row_read_gas,
    row_slot,
    row_value,
    set_keystore,
    write_row_frame,
)
from ..eip8141_frame_transactions.proof_helpers import LEANSPHINCS_KEY
from ..eip8141_frame_transactions.spec import Spec as FrameSpec
from ..eip8141_frame_transactions.spec import ref_spec_8141

REFERENCE_SPEC_GIT_PATH = ref_spec_8141.git_path
REFERENCE_SPEC_VERSION = ref_spec_8141.version

pytestmark = [
    pytest.mark.valid_from("EIP7851"),
    # The Keystore has a fixed address.
    pytest.mark.pre_alloc_mutable,
    # A live network sets a delegation only through an authorization,
    # which cannot write the ECDSA-disabled designation.
    pytest.mark.execute(
        pytest.mark.skip(reason="Requires an ECDSA-disabled pre-state")
    ),
]

INVALID_EXECUTION = TransactionException.TYPE_6_INVALID_FRAME_EXECUTION

RECORDS_ITS_RUN = Op.SSTORE(1, 1) + Op.STOP
"""Code that stores 1 in slot 1, so the post-state shows that it ran."""

KEY_LENGTHS = [32, 33, 40, 64]
"""
Key lengths at the claim bounds, just past the longest key that is its own
id, and of a leanSPHINCS key.
"""


def set_delegate_data(delegate: Address, name: bytes = b"") -> bytes:
    """Return the set-delegate operation's input, naming the key `name`."""
    return FrameSpec.SET_DELEGATE_SELECTOR + delegate + bytes(name)


def set_delegate_frame(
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
        "state_gas_limit": state_gas,
    }
    if "gas_limit_delta" not in overrides:
        fields["gas_limit"] = BUDGET
    fields.update(overrides)
    return Frame.sender(**fields)


def first_delegation_gas(
    fork: Fork, *, sender_exists: bool = True, **warmth: bool
) -> Dict[str, int]:
    """
    Return the execution and state gas of moving an account without code to
    the default code: the read of its row, then the indicator's write.
    """
    costs = fork.gas_costs()
    state = costs.AUTH_BASE
    if not sender_exists:
        state += costs.NEW_ACCOUNT
    return {
        "execution_gas": row_read_gas(fork, **warmth)
        + costs.OPCODE_SETSELFDELEGATE_WRITE,
        "state_gas": state,
    }


@pytest.mark.parametrize("msg_length", [32, 40])
@pytest.mark.parametrize("key_length", KEY_LENGTHS)
def test_approves_on_a_proof_of_the_named_key(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    key_length: int,
    msg_length: int,
) -> None:
    """
    Approve a `VERIFY` frame that names a key the account holds a full row
    for, on a proof of that key over the signature hash of either length,
    for the cold access of the Keystore and of the row's slot.
    """
    verifier = pre.deploy_contract(code=Op.STOP)
    key = make_key(key_length)
    account = fund_default_code_account(pre)
    row = full_row(account, key, verifier)
    set_keystore(pre, row)
    recorder = pre.deploy_contract(code=RECORDS_ITS_RUN)
    tx = Transaction(
        sender=account,
        frames=[
            key_proof(verifier, key, msg_length=msg_length),
            Frame.verify(data=key, execution_gas=row_read_gas(fork)),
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
        expected_block_access_list=BlockAccessListExpectation(
            account_expectations={
                FrameSpec.KEYSTORE: BalAccountExpectation(
                    storage_reads=list(row), storage_changes=[]
                ),
                FrameSpec.DEFAULT_ACCOUNT: None,
            }
        ),
        post={
            account: Account(
                code=DEFAULT_CODE_DELEGATION, storage={}, nonce=2
            ),
            FrameSpec.KEYSTORE: Account(storage=row),
            recorder: Account(storage={1: 1}),
        },
    )


@pytest.mark.exception_test
@pytest.mark.parametrize(
    "shape",
    [
        "no_proof",
        "ecdsa_key",
        "other_key_proven",
        "shorter_key_proven",
        "other_verifier",
        "other_msg",
        "no_name",
        "name_of_31_bytes",
        "name_of_65_bytes",
        "longer_name",
        "no_row",
        "row_of_another_account",
        "row_without_verifier",
        "config_lowest_bit",
        "config_highest_bit",
        "row_in_own_storage",
    ],
)
def test_rejects_without_a_proof_of_a_full_row(
    state_test: StateTestFiller, pre: Alloc, shape: str
) -> None:
    """
    Reject the transaction of an account delegated to the default code
    unless its `VERIFY` frame names a key that a full row of the account
    holds and that a proof frame proves under the row's verifier.
    """
    verifier = pre.deploy_contract(code=Op.STOP)
    key = make_key(40)
    account = fund_default_code_account(pre)
    row = full_row(account, key, verifier)
    proofs: List[Frame] = [key_proof(verifier, key)]
    name = bytes(key)
    prove_sender = True
    if shape == "no_proof":
        proofs = []
        prove_sender = False
    elif shape == "ecdsa_key":
        # The framework then proves the account's own secp256k1 key.
        proofs = []
    elif shape == "other_key_proven":
        proofs = [key_proof(verifier, make_key(40, seed=2))]
    elif shape == "shorter_key_proven":
        proofs = [key_proof(verifier, key[:-1])]
    elif shape == "other_verifier":
        proofs = [key_proof(pre.deploy_contract(code=Op.STOP), key)]
    elif shape == "other_msg":
        proofs = [key_proof(verifier, key, msg=b"\x01" * 32)]
    elif shape == "no_name":
        name = b""
    elif shape in ("name_of_31_bytes", "name_of_65_bytes"):
        # A row exists for the name, which is out of the claim bounds.
        name = bytes(make_key(31 if shape == "name_of_31_bytes" else 65))
        row = full_row(account, name, verifier)
    elif shape == "longer_name":
        name = name + b"\x00"
    elif shape == "no_row":
        row = {}
    elif shape == "row_of_another_account":
        row = full_row(pre.fund_eoa(), key, verifier)
    elif shape == "row_without_verifier":
        row = {row_slot(account, key): row_value(Address(0), config=1)}
    elif shape == "config_lowest_bit":
        row = {row_slot(account, key): row_value(verifier, config=1)}
    elif shape == "config_highest_bit":
        row = {row_slot(account, key): row_value(verifier, config=2**95)}
    elif shape == "row_in_own_storage":
        storage = Storage()
        for slot, value in row.items():
            storage[slot] = value
        row = {}
        account = pre.fund_eoa(
            delegation=FrameSpec.DEFAULT_ACCOUNT,
            delegation_designation=DelegationDesignation.ECDSA_DISABLED,
            storage=storage,
        )
    else:
        raise ValueError(shape)
    set_keystore(pre, row)
    recorder = pre.deploy_contract(code=RECORDS_ITS_RUN)
    tx = Transaction(
        sender=account,
        frames=[
            *proofs,
            Frame.verify(data=name),
            Frame.sender(target=recorder),
        ],
        prove_sender=prove_sender,
        error=INVALID_EXECUTION,
    )
    state_test(
        pre=pre,
        tx=tx,
        post={
            account: Account(code=DEFAULT_CODE_DELEGATION, nonce=1),
            recorder: Account(storage={}),
        },
    )


@pytest.mark.exception_test
def test_no_account_has_a_row_without_a_keystore(
    state_test: StateTestFiller, pre: Alloc
) -> None:
    """
    Reject the transaction of an account delegated to the default code
    while the Keystore is not deployed.
    """
    verifier = pre.deploy_contract(code=Op.STOP)
    key = make_key(40)
    account = fund_default_code_account(pre)
    tx = Transaction(
        sender=account,
        frames=[key_proof(verifier, key), Frame.verify(data=key)],
        error=INVALID_EXECUTION,
    )
    state_test(
        pre=pre,
        tx=tx,
        post={
            account: Account(nonce=1),
            FrameSpec.KEYSTORE: Account.NONEXISTENT,
        },
    )


@pytest.mark.exception_test
def test_an_account_without_code_does_not_answer_to_its_rows(
    state_test: StateTestFiller, pre: Alloc
) -> None:
    """
    Reject the transaction of an account without code whose `VERIFY` frame
    names a key it holds a full row for, with that key and its ECDSA key
    both proven: only an empty name names its key.
    """
    verifier = pre.deploy_contract(code=Op.STOP)
    key = make_key(40)
    account = pre.fund_eoa()
    set_keystore(pre, full_row(account, key, verifier))
    tx = Transaction(
        sender=account,
        frames=[
            Frame.proof(account),
            key_proof(verifier, key),
            Frame.verify(data=key),
        ],
        error=INVALID_EXECUTION,
    )
    state_test(pre=pre, tx=tx, post={account: Account(nonce=0)})


def test_a_key_hash_names_the_row_of_the_longer_key(
    state_test: StateTestFiller, pre: Alloc, fork: Fork
) -> None:
    """
    Approve on the hash of a longer key as a key of its own, under a
    verifier that accepts it: both have the same id, so the same row.
    """
    verifier = pre.deploy_contract(code=Op.STOP)
    key = make_key(40)
    account = fund_default_code_account(pre)
    set_keystore(pre, full_row(account, key, verifier))
    hashed = Bytes(key_id(key))
    tx = Transaction(
        sender=account,
        frames=[
            key_proof(verifier, hashed),
            Frame.verify(data=hashed, execution_gas=row_read_gas(fork)),
        ],
    ).resolve_frames(fork, pin_total_gas=False)
    state_test(pre=pre, tx=tx, post={account: Account(nonce=2)})


def test_each_full_row_is_a_key_of_its_own(
    blockchain_test: BlockchainTestFiller, pre: Alloc, fork: Fork
) -> None:
    """
    Add a row for a second key with the first, then send a transaction with
    each key alone: an account can hold the old and the new key at once
    while it replaces one.
    """
    verifier = pre.deploy_contract(code=Op.STOP)
    old_key = make_key(40)
    new_key = make_key(32, seed=2)
    account = fund_default_code_account(pre)
    old_row = full_row(account, old_key, verifier)
    new_row = full_row(account, new_key, verifier)
    set_keystore(pre, old_row)

    def approved_by(key: Bytes, nonce: int, *frames: Frame) -> Transaction:
        return Transaction(
            sender=account,
            nonce=nonce,
            frames=[
                key_proof(verifier, key),
                Frame.verify(data=key, execution_gas=row_read_gas(fork)),
                *frames,
            ],
        ).resolve_frames(fork, pin_total_gas=False)

    adds_row = write_row_frame(fork, new_key, row_value(verifier))
    blockchain_test(
        pre=pre,
        blocks=[
            Block(txs=[approved_by(old_key, 1, adds_row)]),
            Block(txs=[approved_by(new_key, 2), approved_by(old_key, 3)]),
        ],
        post={
            account: Account(code=DEFAULT_CODE_DELEGATION, nonce=4),
            FrameSpec.KEYSTORE: Account(storage={**old_row, **new_row}),
        },
    )


@pytest.mark.parametrize(
    "budget",
    [
        "exact",
        pytest.param("one_short", marks=pytest.mark.exception_test),
    ],
)
def test_verify_frame_pays_for_the_row(
    state_test: StateTestFiller, pre: Alloc, fork: Fork, budget: str
) -> None:
    """
    Halt the `VERIFY` frame, invalidating the transaction, when its budget
    is one gas short of the row's read.
    """
    verifier = pre.deploy_contract(code=Op.STOP)
    key = make_key(40)
    account = fund_default_code_account(pre)
    set_keystore(pre, full_row(account, key, verifier))
    delta = 0 if budget == "exact" else -1
    tx = Transaction(
        sender=account,
        frames=[
            key_proof(verifier, key),
            Frame.verify(
                data=key,
                execution_gas=row_read_gas(fork),
                gas_limit_delta=delta,
            ),
        ],
        error=INVALID_EXECUTION if delta else None,
    ).resolve_frames(fork, pin_total_gas=False)
    state_test(
        pre=pre,
        tx=tx,
        post={account: Account(nonce=1 if delta else 2)},
    )


@pytest.mark.parametrize("short", ["of_the_slot", "of_the_account"])
def test_halted_row_read_leaves_no_trace(
    state_test: StateTestFiller, pre: Alloc, fork: Fork, short: str
) -> None:
    """
    Halt a set-delegate frame that cannot cover the row's read, whether its
    budget would cover the Keystore's account alone or not even that. The
    read is one charge, so the block access list records neither.
    """
    verifier = pre.deploy_contract(code=Op.STOP)
    key = make_key(40)
    account = pre.fund_eoa()
    row = full_row(account, key, verifier)
    set_keystore(pre, row)
    account_gas = Op.BALANCE.with_metadata(address_warm=False).gas_cost(fork)
    if short == "of_the_slot":
        covered = row_read_gas(fork) - 1
        assert covered > account_gas
    elif short == "of_the_account":
        covered = account_gas - 1
    else:
        raise ValueError(short)
    tx = Transaction(
        sender=account,
        frames=[
            Frame.proof(account),
            key_proof(verifier, key),
            Frame.verify(),
            set_delegate_frame(
                set_delegate_data(FrameSpec.DEFAULT_ACCOUNT, key),
                execution_gas=covered,
                gas_limit_delta=0,
                state_gas=0,
                outcome=FrameOutcome.HALT,
            ),
        ],
    ).resolve_frames(fork, pin_total_gas=False)
    state_test(
        pre=pre,
        tx=tx,
        expected_block_access_list=BlockAccessListExpectation(
            account_expectations={FrameSpec.KEYSTORE: None}
        ),
        post={account: Account(code=b"", nonce=1)},
    )


@pytest.mark.parametrize("sender", ["exists", "does_not_exist"])
@pytest.mark.parametrize("key_length", KEY_LENGTHS)
def test_moves_an_account_to_the_default_code(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    key_length: int,
    sender: str,
) -> None:
    """
    Write a row and move the account to the default code in one atomic
    batch, on proofs of its ECDSA key and of the row's key. The Keystore and
    the slot that the first frame wrote are warm for the second.
    """
    verifier = pre.deploy_contract(code=Op.STOP)
    key = make_key(key_length)
    set_keystore(pre)
    batch = Frame.batch(
        write_row_frame(fork, key, row_value(verifier)),
        set_delegate_frame(
            set_delegate_data(FrameSpec.DEFAULT_ACCOUNT, key),
            **first_delegation_gas(
                fork,
                sender_exists=sender == "exists",
                keystore_warm=True,
                row_warm=True,
            ),
        ),
    )
    if sender == "exists":
        account = pre.fund_eoa()
        tx = Transaction(
            sender=account,
            frames=[
                Frame.proof(account),
                key_proof(verifier, key),
                Frame.verify(),
                *batch,
            ],
        ).resolve_frames(fork, pin_total_gas=False)
    elif sender == "does_not_exist":
        # Payment is approved after the batch, so the sender does not exist
        # when it runs, and the payer's approval creates it.
        account = pre.fund_eoa(amount=0)
        payer = pre.fund_eoa()
        tx = Transaction(
            sender=account,
            frames=[
                Frame.proof(account),
                key_proof(verifier, key),
                Frame.proof(payer),
                Frame.verify(flags=FrameFlag.APPROVE_EXECUTION),
                *batch,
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
            account: Account(
                code=DEFAULT_CODE_DELEGATION, storage={}, nonce=1
            ),
            FrameSpec.KEYSTORE: Account(
                storage=full_row(account, key, verifier)
            ),
        },
    )


@pytest.mark.parametrize(
    "keystore_warm,row_warm",
    [
        pytest.param(False, False, id="cold"),
        pytest.param(True, False, id="keystore_warm"),
        pytest.param(True, True, id="row_warm"),
    ],
)
def test_move_to_the_default_code_pays_for_warmth(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    keystore_warm: bool,
    row_warm: bool,
) -> None:
    """
    Price the Keystore's account and the row's slot by their own warmth in a
    move to the default code, halting it one gas short of the write.
    """
    verifier = pre.deploy_contract(code=Op.STOP)
    key = make_key(40)
    account = pre.fund_eoa()
    set_keystore(pre, full_row(account, key, verifier))
    warming: List[Frame] = []
    if row_warm:
        # Writing the row it already holds creates no state.
        warming = [
            write_row_frame(fork, key, row_value(verifier), state_gas_used=0)
        ]
    elif keystore_warm:
        warming = [
            write_row_frame(fork, make_key(40, seed=2), row_value(verifier))
        ]
    gas = first_delegation_gas(
        fork, keystore_warm=keystore_warm, row_warm=row_warm
    )
    data = set_delegate_data(FrameSpec.DEFAULT_ACCOUNT, key)
    tx = Transaction(
        sender=account,
        frames=[
            Frame.proof(account),
            key_proof(verifier, key),
            Frame.verify(),
            *warming,
            set_delegate_frame(
                data,
                execution_gas=gas["execution_gas"],
                state_gas=0,
                state_gas_limit=gas["state_gas"],
                gas_limit_delta=-1,
                outcome=FrameOutcome.HALT,
            ),
            # The halted frame warmed nothing.
            set_delegate_frame(data, gas_limit_delta=0, **gas),
        ],
    ).resolve_frames(fork, pin_total_gas=False)
    state_test(
        pre=pre,
        tx=tx,
        post={account: Account(code=DEFAULT_CODE_DELEGATION, nonce=1)},
    )


@pytest.mark.parametrize(
    "shape",
    [
        "no_name",
        "name_of_31_bytes",
        "name_of_65_bytes",
        "no_row",
        "config_set",
        "new_key_unproven",
        "new_key_under_another_verifier",
        "new_key_over_another_msg",
    ],
)
def test_move_to_the_default_code_reverts(
    state_test: StateTestFiller, pre: Alloc, fork: Fork, shape: str
) -> None:
    """
    Revert the move of an account without code to the default code, writing
    nothing, unless its data names a key that a full row of the account
    holds and that the transaction proves under the row's verifier.
    """
    verifier = pre.deploy_contract(code=Op.STOP)
    key = make_key(40)
    account = pre.fund_eoa()
    row = full_row(account, key, verifier)
    proofs = [key_proof(verifier, key)]
    name = bytes(key)
    execution_gas = row_read_gas(fork)
    if shape == "no_name":
        name = b""
        execution_gas = 0
    elif shape in ("name_of_31_bytes", "name_of_65_bytes"):
        name = bytes(make_key(31 if shape == "name_of_31_bytes" else 65))
        row = full_row(account, name, verifier)
        execution_gas = 0
    elif shape == "no_row":
        row = {}
    elif shape == "config_set":
        row = {row_slot(account, key): row_value(verifier, config=1)}
    elif shape == "new_key_unproven":
        proofs = []
    elif shape == "new_key_under_another_verifier":
        proofs = [key_proof(pre.deploy_contract(code=Op.STOP), key)]
    elif shape == "new_key_over_another_msg":
        proofs = [key_proof(verifier, key, msg=b"\x01" * 32)]
    else:
        raise ValueError(shape)
    set_keystore(pre, row)
    tx = Transaction(
        sender=account,
        frames=[
            Frame.proof(account),
            *proofs,
            Frame.verify(),
            # No state gas: a check made after a state charge would halt the
            # frame instead of reverting it.
            set_delegate_frame(
                set_delegate_data(FrameSpec.DEFAULT_ACCOUNT, name),
                execution_gas=execution_gas,
                state_gas=0,
                outcome=FrameOutcome.REVERT,
            ),
        ],
    ).resolve_frames(fork, pin_total_gas=False)
    state_test(pre=pre, tx=tx, post={account: Account(code=b"", nonce=1)})


def test_move_to_the_default_code_is_undone_with_its_batch(
    state_test: StateTestFiller, pre: Alloc, fork: Fork
) -> None:
    """
    Undo the row and the delegation when a later frame of their atomic batch
    reverts.
    """
    verifier = pre.deploy_contract(code=Op.STOP)
    key = make_key(40)
    account = pre.fund_eoa()
    set_keystore(pre)
    reverter = pre.deploy_contract(code=Op.REVERT(0, 0))
    gas = first_delegation_gas(fork, keystore_warm=True, row_warm=True)
    tx = Transaction(
        sender=account,
        frames=[
            Frame.proof(account),
            key_proof(verifier, key),
            Frame.verify(),
            *Frame.batch(
                write_row_frame(
                    fork, key, row_value(verifier), state_gas_used=0
                ),
                set_delegate_frame(
                    set_delegate_data(FrameSpec.DEFAULT_ACCOUNT, key),
                    state_gas_used=0,
                    **gas,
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
        post={
            account: Account(code=b"", nonce=1),
            FrameSpec.KEYSTORE: Account(storage={}),
        },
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
    Move an account to the default code with a leanSPHINCS key and have its
    next transaction approve on a proof of that key alone. A proof of its
    ECDSA key, which the move turned off, no longer approves.
    """
    account = pre.fund_eoa()
    public_key = LEANSPHINCS_KEY.public_key
    verifier = FrameSpec.LEANSPHINCS_VERIFIER
    set_keystore(pre)
    moves = Transaction(
        sender=account,
        nonce=0,
        frames=[
            Frame.proof(account),
            Frame.proof(LEANSPHINCS_KEY),
            Frame.verify(),
            *Frame.batch(
                write_row_frame(fork, public_key, row_value(verifier)),
                set_delegate_frame(
                    set_delegate_data(FrameSpec.DEFAULT_ACCOUNT, public_key),
                    **first_delegation_gas(
                        fork, keystore_warm=True, row_warm=True
                    ),
                ),
            ),
        ],
    ).resolve_frames(fork, pin_total_gas=False)
    recorder = pre.deploy_contract(code=RECORDS_ITS_RUN)
    if proves == "new_key":
        proof = Frame.proof(LEANSPHINCS_KEY)
        name = public_key
        error = None
    elif proves == "ecdsa_key":
        proof = Frame.proof(account)
        name = Bytes(b"")
        error = INVALID_EXECUTION
    else:
        raise ValueError(proves)
    later = Transaction(
        sender=account,
        nonce=1,
        frames=[
            proof,
            Frame.verify(data=name),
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
            Block(txs=[moves]),
            Block(txs=[later], exception=error),
        ],
        post={
            account: Account(
                code=DEFAULT_CODE_DELEGATION, nonce=1 if error else 2
            ),
            recorder: Account(storage={} if error else {1: 1}),
        },
    )


def test_moves_from_the_default_code_to_a_wallet(
    state_test: StateTestFiller, pre: Alloc, fork: Fork
) -> None:
    """
    Replace the delegation to the default code with one to a wallet, on the
    key the data names, charging no state gas for the indicator the account
    already has. The row stays, and the next frame runs the wallet.
    """
    verifier = pre.deploy_contract(code=Op.STOP)
    key = make_key(40)
    account = fund_default_code_account(pre)
    row = full_row(account, key, verifier)
    set_keystore(pre, row)
    wallet = pre.deploy_contract(code=RECORDS_ITS_RUN)
    tx = Transaction(
        sender=account,
        frames=[
            key_proof(verifier, key),
            Frame.verify(data=key, execution_gas=row_read_gas(fork)),
            set_delegate_frame(
                set_delegate_data(wallet, key),
                execution_gas=row_read_gas(
                    fork, keystore_warm=True, row_warm=True
                )
                + fork.gas_costs().OPCODE_SETSELFDELEGATE_WRITE,
                state_gas=0,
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
                storage={1: 1},
                nonce=2,
            ),
            FrameSpec.KEYSTORE: Account(storage=row),
        },
    )


@pytest.mark.parametrize(
    "shape",
    [
        "default_account",
        "zero_delegate",
        "one_byte_short",
        "no_name",
        "name_without_a_row",
        "name_unproven",
    ],
)
def test_move_from_the_default_code_reverts(
    state_test: StateTestFiller, pre: Alloc, fork: Fork, shape: str
) -> None:
    """
    Revert the set-delegate operation of an account delegated to the default
    code, before its row is read for malformed data or for the default
    account, which it already has, and after it for a name that is no proven
    key.
    """
    verifier = pre.deploy_contract(code=Op.STOP)
    key = make_key(40)
    other_key = make_key(40, seed=2)
    account = fund_default_code_account(pre)
    rows = full_row(account, key, verifier)
    wallet = pre.deploy_contract(code=Op.STOP)
    execution_gas = 0
    if shape == "default_account":
        data = set_delegate_data(FrameSpec.DEFAULT_ACCOUNT, key)
    elif shape == "zero_delegate":
        data = set_delegate_data(Address(0), key)
    elif shape == "one_byte_short":
        data = set_delegate_data(wallet)[:-1]
    elif shape == "no_name":
        data = set_delegate_data(wallet)
    elif shape in ("name_without_a_row", "name_unproven"):
        data = set_delegate_data(wallet, other_key)
        execution_gas = row_read_gas(fork, keystore_warm=True)
        if shape == "name_unproven":
            rows.update(full_row(account, other_key, verifier))
    else:
        raise ValueError(shape)
    set_keystore(pre, rows)
    tx = Transaction(
        sender=account,
        frames=[
            key_proof(verifier, key),
            Frame.verify(data=key, execution_gas=row_read_gas(fork)),
            set_delegate_frame(
                data,
                execution_gas=execution_gas,
                state_gas=0,
                outcome=FrameOutcome.REVERT,
            ),
        ],
    ).resolve_frames(fork, pin_total_gas=False)
    state_test(
        pre=pre,
        tx=tx,
        post={account: Account(code=DEFAULT_CODE_DELEGATION, nonce=2)},
    )


@pytest.mark.parametrize("operation", ["set_delegate", "vouch"])
def test_operation_proves_the_key_itself(
    state_test: StateTestFiller, pre: Alloc, fork: Fork, operation: str
) -> None:
    """
    Revert an operation of an account that its wallet approved and then
    moved to the default code, as no proof frame proves the key it names:
    the operations test the claim themselves, not the sender's approval.
    """
    verifier = pre.deploy_contract(code=Op.STOP)
    key = make_key(40)
    # Called without data, the wallet approves, and called with data, it
    # moves the account to the default code.
    wallet = pre.deploy_contract(
        code=Conditional(
            condition=Op.ISZERO(Op.CALLDATASIZE),
            if_true=Op.APPROVE(
                0, 0, FrameFlag.APPROVE_EXECUTION | FrameFlag.APPROVE_PAYMENT
            ),
            if_false=Op.SETSELFDELEGATE(FrameSpec.DEFAULT_ACCOUNT) + Op.STOP,
        )
    )
    account = pre.fund_eoa(
        delegation=wallet,
        delegation_designation=DelegationDesignation.ECDSA_DISABLED,
    )
    set_keystore(pre, full_row(account, key, verifier))
    if operation == "set_delegate":
        data = set_delegate_data(pre.deploy_contract(code=Op.STOP), key)
    elif operation == "vouch":
        data = FrameSpec.VOUCH_SELECTOR + b"\x01" * 64 + bytes(key)
    else:
        raise ValueError(operation)
    tx = Transaction(
        sender=account,
        frames=[
            Frame.verify(gas_limit=BUDGET, pin_gas=False),
            Frame.sender(
                data=b"\x01",
                gas_limit=BUDGET,
                state_gas_limit=0,
                state_gas_used=0,
                pin_gas=False,
            ),
            set_delegate_frame(
                data,
                execution_gas=row_read_gas(fork),
                state_gas=0,
                outcome=FrameOutcome.REVERT,
            ),
        ],
        prove_sender=False,
    ).resolve_frames(fork, pin_total_gas=False)
    state_test(
        pre=pre,
        tx=tx,
        post={account: Account(code=DEFAULT_CODE_DELEGATION, nonce=2)},
    )


@pytest.mark.exception_test
def test_proof_frame_cannot_target_the_default_code(
    state_test: StateTestFiller, pre: Alloc
) -> None:
    """
    Reject a transaction whose proof frame targets an account delegated to
    the default code: a verifier cannot be a delegated account.
    """
    verifier = pre.deploy_contract(code=Op.STOP)
    key = make_key(40)
    account = fund_default_code_account(pre)
    other = fund_default_code_account(pre)
    set_keystore(
        pre,
        full_row(account, key, verifier),
        full_row(other, key, verifier),
    )
    tx = Transaction(
        sender=account,
        frames=[
            key_proof(verifier, key),
            key_proof(other, key),
            Frame.verify(data=key),
        ],
        error=INVALID_EXECUTION,
    )
    state_test(pre=pre, tx=tx, post={account: Account(nonce=1)})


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
    Approve on a row's key only for the ECDSA-disabled delegation to the
    default account. An EIP-7702 delegation to it is followed to an address
    without code, which approves nothing.
    """
    verifier = pre.deploy_contract(code=Op.STOP)
    key = make_key(40)
    account = fund_default_code_account(pre, designation)
    set_keystore(pre, full_row(account, key, verifier))
    valid = designation == DelegationDesignation.ECDSA_DISABLED
    tx = Transaction(
        sender=account,
        frames=[key_proof(verifier, key), Frame.verify(data=key)],
        error=None if valid else INVALID_EXECUTION,
    )
    state_test(
        pre=pre, tx=tx, post={account: Account(nonce=2 if valid else 1)}
    )


def test_account_is_born_on_the_default_code(
    state_test: StateTestFiller, pre: Alloc, fork: Fork
) -> None:
    """
    Deploy an account at its counterfactual address in its first
    transaction: its initcode calls the Keystore to write its row and moves
    it to the default code with `SETSELFDELEGATE`, and its `VERIFY` frame
    then approves on a proof of the row's key.
    """
    verifier = pre.deploy_contract(code=Op.STOP)
    key = make_key(40)
    set_keystore(pre)
    initcode = (
        Op.MSTORE(0, Hash(key_id(key)))
        + Op.MSTORE(32, row_value(verifier))
        + Op.POP(
            Op.CALL(address=FrameSpec.KEYSTORE, args_offset=0, args_size=64)
        )
        + Op.SETSELFDELEGATE(delegate_address=FrameSpec.DEFAULT_ACCOUNT)
    )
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
            key_proof(verifier, key, gas_limit=CONTRACT_VERIFIER_GAS),
            Frame.default(
                target=factory,
                data=bytes(salt) + bytes(initcode),
                gas_limit=1_000_000,
                state_gas_limit=2_000_000,
            ),
            Frame.verify(data=key),
            Frame.sender(
                target=recorder, gas_limit=BUDGET, state_gas_limit=BUDGET
            ),
        ],
    )
    state_test(
        pre=pre,
        tx=tx,
        post={
            account: Account(
                code=DEFAULT_CODE_DELEGATION, storage={}, nonce=2
            ),
            FrameSpec.KEYSTORE: Account(
                storage=full_row(account, key, verifier)
            ),
            recorder: Account(storage={1: 1}),
        },
    )
