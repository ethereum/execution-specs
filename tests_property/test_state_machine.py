"""
Model-based test of each fork's `state_tracker`.

A state machine runs account, storage, snapshot, rollback and commit
operations on a `TransactionState` over a random pre-state, and checks every
read, original value and transient value against a plain Python model, so
reads also fall through to earlier transactions and the pre-state. Which
operations a fork has is asked of the framework's fork, and plain tests
below walk the sequences a random run reaches too rarely to rely on. All of
it is a unit test of the spec's own data structure.
"""

import copy
from dataclasses import replace
from types import ModuleType
from typing import (
    Any,
    Callable,
    Dict,
    List,
    NamedTuple,
    Set,
    Tuple,
)

import pytest
from ethereum_types.bytes import Bytes, Bytes20, Bytes32
from ethereum_types.numeric import U256, Uint
from execution_testing.forks import Fork
from hypothesis import strategies as st
from hypothesis.stateful import (
    RuleBasedStateMachine,
    initialize,
    invariant,
    precondition,
    rule,
)

from ethereum.crypto.hash import keccak256
from ethereum.state import EMPTY_CODE_HASH, Account
from ethereum.state_mpt import State, set_account, set_storage, store_code
from ethereum_spec_tools.forks import Hardfork

from .forks import requires, targets

# Small pools, so that operations often hit the same account or slot.
ADDRESSES = [Bytes20(bytes([i]) * 20) for i in range(1, 5)]
KEYS = [Bytes32(bytes([i]) * 32) for i in range(1, 4)]
CODES = [b"", b"\x01", b"\x02"]
CODE_HASHES = [keccak256(code) for code in CODES]
# Codes only `set_code` writes, so the pre-state does not hold them.
NEW_CODES = [b"\x60\x00", b"\x01\x02\x03"]
CODE_OF = {bytes(keccak256(code)): code for code in CODES + NEW_CODES}


def keeps_empty_accounts(fork: Fork) -> bool:
    """
    Return whether a change that leaves an account empty keeps it, for a
    sweep at the end of the transaction to delete.
    """
    # EIP-7523 rules out empty accounts from the Merge (EIP-3675) on, and
    # the tracker then deletes one as soon as a change leaves it empty.
    return not fork.is_eip_enabled(3675)


def records_reads(fork: Fork) -> bool:
    """Return whether the tracker records reads, as EIP-7928 needs."""
    return fork.header_bal_hash_required()


class ModelAccount(NamedTuple):
    """An account in the model; the defaults make an empty account."""

    nonce: int = 0
    balance: int = 0
    code_hash: bytes = bytes(EMPTY_CODE_HASH)


Accounts = Dict[Bytes20, ModelAccount]
Storage = Dict[Bytes20, Dict[Bytes32, int]]


@st.composite
def pre_states(draw: st.DrawFn) -> Tuple[Accounts, Storage]:
    """Return a few non-empty accounts, some with storage."""
    accounts = draw(
        st.dictionaries(
            st.sampled_from(ADDRESSES),
            st.builds(
                ModelAccount,
                st.integers(1, 3),
                st.integers(0, 3),
                st.sampled_from([bytes(h) for h in CODE_HASHES]),
            ),
            max_size=3,
        )
    )
    storage = {
        address: draw(
            st.dictionaries(st.sampled_from(KEYS), st.integers(1, 3))
        )
        for address in accounts
    }
    return accounts, {a: slots for a, slots in storage.items() if slots}


def spec_state(accounts: Accounts, storage: Storage) -> State:
    """Return the spec's pre-state holding the model's accounts."""
    state = State()
    # A committed account's code is looked up by its hash, so the state
    # holds every code an account here can name.
    for code in CODES:
        store_code(state, Bytes(code))
    for address, account in accounts.items():
        set_account(
            state,
            address,
            Account(
                nonce=Uint(account.nonce),
                balance=U256(account.balance),
                code_hash=Bytes32(account.code_hash),
            ),
        )
        for key, value in storage.get(address, {}).items():
            set_storage(state, address, key, U256(value))
    return state


_ADDRESS = st.sampled_from(ADDRESSES)
_KEY = st.sampled_from(KEYS)
_AMOUNT = st.integers(0, 10)

OPERATIONS: Dict[str, Dict[str, st.SearchStrategy[Any]]] = {
    "set_account": {
        "addr": _ADDRESS,
        "nonce": st.integers(0, 5),
        "balance": _AMOUNT,
        "code_hash": st.sampled_from(CODE_HASHES),
    },
    "delete_account": {"addr": _ADDRESS},
    "increment_nonce": {"addr": _ADDRESS},
    "create_ether": {"addr": _ADDRESS, "amount": _AMOUNT},
    "set_balance": {"addr": _ADDRESS, "amount": _AMOUNT},
    "move_ether": {
        "sender": _ADDRESS,
        "recipient": _ADDRESS,
        "amount": _AMOUNT,
    },
    "overdraw": {"sender": _ADDRESS, "recipient": _ADDRESS},
    "set_code": {"addr": _ADDRESS, "code": st.sampled_from([b"", *NEW_CODES])},
    "set_storage": {"pick": st.integers(0, 3), "key": _KEY, "value": _AMOUNT},
    "destroy_account": {"addr": _ADDRESS},
    "mark_created": {"addr": _ADDRESS},
    "clear_account": {"addr": _ADDRESS},
    "touch": {"addr": _ADDRESS},
    "sweep": {"touched": st.sets(_ADDRESS)},
    "set_transient": {"addr": _ADDRESS, "key": _KEY, "value": _AMOUNT},
    "read": {"addr": _ADDRESS, "key": _KEY},
    "read_pre_transaction": {"addr": _ADDRESS},
    "snapshot": {},
    "rollback": {},
    "commit": {},
}
"""The machine's operations, each with the strategies of its arguments."""

GATED: Dict[str, Callable[[Fork], bool]] = {
    "clear_account": lambda fork: fork.is_eip_enabled(8246),
    "read_pre_transaction": lambda fork: fork.is_eip_enabled(2780),
    "touch": keeps_empty_accounts,
    "sweep": keeps_empty_accounts,
}
"""
The operations only some forks have, with the condition asked of the
framework's fork. A fork that meets it and lacks the function fails.
"""


def commit(fork: Fork, spec: Hardfork, tx: Any) -> None:
    """Commit a transaction to its block."""
    tracker = spec.module("state_tracker")
    if records_reads(fork):
        builder = spec.module("block_access_lists").BlockAccessListBuilder()
        tracker.incorporate_tx_into_block(tx, builder)
    else:
        tracker.incorporate_tx_into_block(tx)


class StateTrackerMachine(RuleBasedStateMachine):
    """Run a fork's `state_tracker` against a model of accounts."""

    fork: Fork
    tracker: ModuleType
    spec: Hardfork

    def __init__(self) -> None:
        super().__init__()
        self.accounts: Accounts = {}
        self.storage: Storage = {}
        self.original: Storage = {}
        self.committed: Accounts = {}
        self.transient: Dict[Tuple[Bytes20, Bytes32], int] = {}
        self.created: Set[Bytes20] = set()
        self.read_accounts: Set[Bytes20] = set()
        self.read_slots: Set[Tuple[Bytes20, Bytes32]] = set()
        self.written: Dict[Bytes20, Set[Bytes32]] = {}
        """The slots this transaction wrote and has not rolled back."""
        self.snapshots: List[Tuple[Any, ...]] = []

    @initialize(pre=pre_states())
    def start(self, pre: Tuple[Accounts, Storage]) -> None:
        """Open a transaction in a block over a random pre-state."""
        accounts, storage = pre
        block = self.tracker.BlockState(
            pre_state=spec_state(accounts, storage)
        )
        self.tx = self.tracker.TransactionState(parent=block)
        self.accounts = dict(accounts)
        self.storage = copy.deepcopy(storage)
        self.original = copy.deepcopy(storage)
        self.committed = dict(accounts)

    def _probe(self) -> Any:
        """
        Return a view of the transaction to check reads on, so the checks
        add nothing to the reads the transaction records.
        """
        if not records_reads(self.fork):
            return self.tx
        return replace(self.tx, account_reads=set(), storage_reads=set())

    def _account(self, addr: Bytes20) -> ModelAccount:
        """Return the model account, or an empty one if it is absent."""
        return self.accounts.get(addr, ModelAccount())

    def _drop_storage(self, addr: Bytes20) -> None:
        """
        Remove an account's storage. EIP-7928 still lists the slots a
        destroyed account wrote, so this transaction's writes become reads.
        """
        for key in self.written.pop(addr, set()):
            self.read_slots.add((addr, key))
        self.storage.pop(addr, None)

    def _modify(self, addr: Bytes20, account: ModelAccount) -> None:
        """
        Change an account in place, which reads it first, deleting it if it
        is left empty and the fork does so on the spot.
        """
        self.read_accounts.add(addr)
        if account == ModelAccount() and not keeps_empty_accounts(self.fork):
            self.accounts.pop(addr, None)
            self._drop_storage(addr)
        else:
            self.accounts[addr] = account

    def _operations(self) -> List[str]:
        """Return the operations the fork has, the rarer ones weighted up."""
        names = [name for name in OPERATIONS if name not in GATED]
        names += [name for name, gate in GATED.items() if gate(self.fork)]
        names.remove("commit")
        # Hypothesis draws the first of a list several times as often as
        # the rest, so the commit goes there on every fork. A rollback
        # needs a snapshot before it and no commit in between.
        return ["commit", *names, "snapshot", "rollback", "rollback"]

    @rule(data=st.data())
    def step(self, data: st.DataObject) -> None:
        """
        Run one operation with drawn arguments. One rule draws them all,
        because Hypothesis switches whole rules off for a run, which left
        some forks without a single rollback.
        """
        name = data.draw(st.sampled_from(self._operations()))
        arguments = data.draw(st.fixed_dictionaries(OPERATIONS[name]))
        getattr(self, name)(**arguments)

    def set_account(
        self, addr: Bytes20, nonce: int, balance: int, code_hash: Bytes32
    ) -> None:
        """Write an account directly, keeping it even when empty."""
        self.tracker.set_account(
            self.tx,
            addr,
            Account(
                nonce=Uint(nonce), balance=U256(balance), code_hash=code_hash
            ),
        )
        self.accounts[addr] = ModelAccount(nonce, balance, bytes(code_hash))

    def delete_account(self, addr: Bytes20) -> None:
        """Delete an account but keep its storage."""
        self.tracker.set_account(self.tx, addr, None)
        self.accounts.pop(addr, None)

    def increment_nonce(self, addr: Bytes20) -> None:
        """Increment an account's nonce."""
        self.tracker.increment_nonce(self.tx, addr)
        account = self._account(addr)
        self._modify(addr, account._replace(nonce=account.nonce + 1))

    def create_ether(self, addr: Bytes20, amount: int) -> None:
        """Add ether to an account."""
        self.tracker.create_ether(self.tx, addr, U256(amount))
        account = self._account(addr)
        self._modify(addr, account._replace(balance=account.balance + amount))

    def set_balance(self, addr: Bytes20, amount: int) -> None:
        """Set an account's balance, as charging the sender's fee does."""
        self.tracker.set_account_balance(self.tx, addr, U256(amount))
        self._modify(addr, self._account(addr)._replace(balance=amount))

    def move_ether(
        self, sender: Bytes20, recipient: Bytes20, amount: int
    ) -> None:
        """Transfer what the sender can afford between two accounts."""
        amount = min(amount, self._account(sender).balance)
        self.tracker.move_ether(self.tx, sender, recipient, U256(amount))
        # The sender is debited before the recipient is credited, which
        # matters when they are the same account or the sender empties.
        debited = self._account(sender)
        self._modify(
            sender, debited._replace(balance=debited.balance - amount)
        )
        credited = self._account(recipient)
        self._modify(
            recipient, credited._replace(balance=credited.balance + amount)
        )

    def overdraw(self, sender: Bytes20, recipient: Bytes20) -> None:
        """Moving more ether than the sender holds is refused."""
        amount = self._account(sender).balance + 1
        with pytest.raises(AssertionError):
            self.tracker.move_ether(self.tx, sender, recipient, U256(amount))
        # The debit fails first, so only the sender was read.
        self.read_accounts.add(sender)

    def set_code(self, addr: Bytes20, code: bytes) -> None:
        """Set an account's code."""
        self.tracker.set_code(self.tx, addr, Bytes(code))
        account = self._account(addr)
        self._modify(addr, account._replace(code_hash=bytes(keccak256(code))))

    def set_storage(self, pick: int, key: Bytes32, value: int) -> None:
        """Set a storage slot on an account that exists, if one does."""
        if not self.accounts:
            return
        existing = sorted(self.accounts)
        addr = existing[pick % len(existing)]
        self.tracker.set_storage(self.tx, addr, key, U256(value))
        self.storage.setdefault(addr, {})[key] = value
        self.written.setdefault(addr, set()).add(key)
        # A write does not read the slot, only the account it belongs to.
        self.read_accounts.add(addr)

    def destroy_account(self, addr: Bytes20) -> None:
        """Destroy an account and its storage."""
        self.tracker.destroy_account(self.tx, addr)
        self.accounts.pop(addr, None)
        self._drop_storage(addr)

    def mark_created(self, addr: Bytes20) -> None:
        """Mark an account created in this transaction."""
        self.tracker.mark_account_created(self.tx, addr)
        self.created.add(addr)

    def clear_account(self, addr: Bytes20) -> None:
        """Clear an account's nonce, code and storage, keeping its balance."""
        self.tracker.clear_account_preserving_balance(self.tx, addr)
        self._drop_storage(addr)
        balance = self._account(addr).balance
        self._modify(addr, ModelAccount(balance=balance))

    def touch(self, addr: Bytes20) -> None:
        """Touch an account, which makes an absent one exist, empty."""
        self.tracker.touch_account(self.tx, addr)
        self.accounts.setdefault(addr, ModelAccount())

    def sweep(self, touched: Set[Bytes20]) -> None:
        """Delete the touched accounts that are empty (EIP-161)."""
        self.tracker.destroy_touched_empty_accounts(self.tx, touched)
        for addr in touched:
            if self.accounts.get(addr) == ModelAccount():
                del self.accounts[addr]
                self._drop_storage(addr)

    def set_transient(self, addr: Bytes20, key: Bytes32, value: int) -> None:
        """Set a transient storage slot (EIP-1153)."""
        self.tracker.set_transient_storage(self.tx, addr, key, U256(value))
        self.transient[addr, key] = value

    def read(self, addr: Bytes20, key: Bytes32) -> None:
        """Read an account and one of its slots."""
        self.tracker.get_account_optional(self.tx, addr)
        self.tracker.get_storage(self.tx, addr, key)
        self.read_accounts.add(addr)
        self.read_slots.add((addr, key))

    def read_pre_transaction(self, addr: Bytes20) -> None:
        """Read an account as it was before the transaction."""
        self.tracker.get_pre_state_account(self.tx, addr)
        self.read_accounts.add(addr)

    def snapshot(self) -> None:
        """Snapshot the transaction state, nested in any still open."""
        snap = self.tracker.copy_tx_state(self.tx)
        self.snapshots.append(
            (
                snap,
                copy.deepcopy(self.accounts),
                copy.deepcopy(self.storage),
                dict(self.transient),
                copy.deepcopy(self.written),
            )
        )

    def rollback(self) -> None:
        """Roll back to the most recent snapshot, if one is open."""
        if not self.snapshots:
            return
        snap, accounts, storage, transient, written = self.snapshots.pop()
        self.tracker.restore_tx_state(self.tx, snap)
        # Reads are kept, and `mark_account_created` documents that a
        # rollback keeps the mark.
        self.accounts = accounts
        self.storage = storage
        self.transient = transient
        self.written = written

    def commit(self) -> None:
        """Commit the transaction to the block and start the next one."""
        commit(self.fork, self.spec, self.tx)
        self.original = copy.deepcopy(self.storage)
        self.committed = dict(self.accounts)
        self.transient = {}
        self.created = set()
        self.written = {}
        self.snapshots = []

    @invariant()
    def accounts_match(self) -> None:
        """Every account read matches the model."""
        probe = self._probe()
        for addr in ADDRESSES:
            actual = self.tracker.get_account_optional(probe, addr)
            model = self.accounts.get(addr)
            if model is None:
                assert actual is None, f"{addr!r} should be absent"
            else:
                assert actual is not None, f"{addr!r} should exist"
                assert (
                    ModelAccount(
                        int(actual.nonce),
                        int(actual.balance),
                        bytes(actual.code_hash),
                    )
                    == model
                )

    @invariant()
    def storage_matches(self) -> None:
        """Every storage read matches the model."""
        probe = self._probe()
        for addr in ADDRESSES:
            for key in KEYS:
                actual = self.tracker.get_storage(probe, addr, key)
                expected = self.storage.get(addr, {}).get(key, 0)
                assert int(actual) == expected

    @invariant()
    def account_predicates_match(self) -> None:
        """
        Existence, EIP-161 emptiness and liveness, and EIP-684's room for
        a new contract (no nonce and no code) match the model.
        """
        probe = self._probe()
        empty = ModelAccount()
        for addr in ADDRESSES:
            model = self.accounts.get(addr)
            account = model or empty
            assert self.tracker.account_exists(probe, addr) == (
                model is not None
            )
            assert self.tracker.account_exists_and_is_empty(probe, addr) == (
                model == empty
            )
            assert self.tracker.is_account_alive(probe, addr) == (
                model is not None and model != empty
            )
            assert self.tracker.account_deployable(probe, addr) == (
                account.nonce == 0
                and account.code_hash == bytes(EMPTY_CODE_HASH)
            )

    @invariant()
    def code_matches(self) -> None:
        """Every account's code is found by its hash."""
        probe = self._probe()
        for account in self.accounts.values():
            code = self.tracker.get_code(probe, Bytes32(account.code_hash))
            assert bytes(code) == CODE_OF[account.code_hash]

    @precondition(lambda self: self.fork.is_eip_enabled(2780))
    @invariant()
    def pre_transaction_accounts_match(self) -> None:
        """The account before the transaction is the one last committed."""
        probe = self._probe()
        for addr in ADDRESSES:
            actual = self.tracker.get_pre_state_account(probe, addr)
            expected = self.committed.get(addr, ModelAccount())
            assert (
                ModelAccount(
                    int(actual.nonce),
                    int(actual.balance),
                    bytes(actual.code_hash),
                )
                == expected
            )

    @invariant()
    def original_storage_matches(self) -> None:
        """
        The original value of a slot is the one the transaction started
        with, and zero for an account the transaction created.
        """
        for addr in ADDRESSES:
            for key in KEYS:
                actual = self.tracker.get_storage_original(self.tx, addr, key)
                expected = (
                    0
                    if addr in self.created
                    else self.original.get(addr, {}).get(key, 0)
                )
                assert int(actual) == expected

    @invariant()
    def transient_storage_matches(self) -> None:
        """Every transient read matches the model."""
        for addr in ADDRESSES:
            for key in KEYS:
                actual = self.tracker.get_transient_storage(self.tx, addr, key)
                assert int(actual) == self.transient.get((addr, key), 0)

    @precondition(lambda self: records_reads(self.fork))
    @invariant()
    def reads_match(self) -> None:
        """
        The accounts and slots recorded as read are exactly the ones the
        operations read, through rollbacks, in the transaction or, once
        committed, the block.
        """
        # The tracker defines which operation reads; EIP-7928 ("Addresses
        # accessed", "storage_reads") only says a read must be listed.
        block = self.tx.parent
        assert self.read_accounts == (
            self.tx.account_reads | block.account_reads
        )
        assert self.read_slots == (self.tx.storage_reads | block.storage_reads)

    @invariant()
    def created_matches(self) -> None:
        """The created-accounts set matches the model."""
        assert set(self.tx.created_accounts) == self.created


@targets(
    "state_tracker.account_deployable",
    "state_tracker.account_exists",
    "state_tracker.account_exists_and_is_empty",
    "state_tracker.copy_tx_state",
    "state_tracker.create_ether",
    "state_tracker.destroy_account",
    "state_tracker.get_account_optional",
    "state_tracker.get_code",
    "state_tracker.get_storage",
    "state_tracker.get_storage_original",
    "state_tracker.get_transient_storage",
    "state_tracker.incorporate_tx_into_block",
    "state_tracker.increment_nonce",
    "state_tracker.is_account_alive",
    "state_tracker.mark_account_created",
    "state_tracker.move_ether",
    "state_tracker.restore_tx_state",
    "state_tracker.set_account",
    "state_tracker.set_account_balance",
    "state_tracker.set_code",
    "state_tracker.set_storage",
    "state_tracker.set_transient_storage",
)
def test_state_tracker_matches_model(
    fork: Fork,
    spec: Hardfork,
    tracker: ModuleType,
    run_machine: Callable[..., None],
) -> None:
    """The state tracker agrees with the model on every operation sequence."""
    run_machine(StateTrackerMachine, fork=fork, spec=spec, tracker=tracker)


ADDRESS, KEY, OTHER_KEY = ADDRESSES[0], KEYS[0], KEYS[1]
EXISTING = ModelAccount(nonce=1)


def transaction_over(tracker: ModuleType, storage: Dict[Bytes32, int]) -> Any:
    """Open a transaction over a pre-state holding one account's slots."""
    pre_state = spec_state({ADDRESS: EXISTING}, {ADDRESS: storage})
    return tracker.TransactionState(
        parent=tracker.BlockState(pre_state=pre_state)
    )


@targets("state_tracker.copy_tx_state", "state_tracker.restore_tx_state")
def test_rollback_restores_a_rewritten_slot(tracker: ModuleType) -> None:
    """
    A rollback restores a slot the transaction had already written before
    the snapshot.
    """
    tx = transaction_over(tracker, {})
    tracker.set_storage(tx, ADDRESS, KEY, U256(1))
    snapshot = tracker.copy_tx_state(tx)
    tracker.set_storage(tx, ADDRESS, KEY, U256(2))
    tracker.restore_tx_state(tx, snapshot)
    assert tracker.get_storage(tx, ADDRESS, KEY) == U256(1)


@targets(
    "state_tracker.copy_tx_state",
    "state_tracker.destroy_account",
    "state_tracker.restore_tx_state",
)
def test_rollback_undoes_a_destroy(tracker: ModuleType) -> None:
    """A rollback brings back an account destroyed since the snapshot."""
    tx = transaction_over(tracker, {KEY: 5})
    snapshot = tracker.copy_tx_state(tx)
    tracker.destroy_account(tx, ADDRESS)
    assert not tracker.account_exists(tx, ADDRESS)
    assert tracker.get_storage(tx, ADDRESS, KEY) == U256(0)
    # A second snapshot shares nothing with the state it was taken from.
    tracker.copy_tx_state(tx)
    tracker.restore_tx_state(tx, snapshot)
    assert tracker.account_exists(tx, ADDRESS)
    assert tracker.get_storage(tx, ADDRESS, KEY) == U256(5)


@targets(
    "state_tracker.destroy_account",
    "state_tracker.extract_block_diff",
    "state_tracker.get_storage",
    "state_tracker.get_storage_original",
    "state_tracker.incorporate_tx_into_block",
)
def test_destroyed_storage_stays_gone_in_later_transactions(
    fork: Fork, spec: Hardfork, tracker: ModuleType
) -> None:
    """
    A destroyed account's slots read zero in every later transaction,
    whether the pre-state or an earlier transaction of the block set them,
    and an account made again at the address by a later transaction
    starts from empty storage. The block's diff still clears the address
    then, and after it is destroyed a second time.
    """
    untouched = KEYS[2]
    tx = transaction_over(tracker, {KEY: 5, untouched: 3})
    tracker.set_storage(tx, ADDRESS, OTHER_KEY, U256(7))
    commit(fork, spec, tx)

    tracker.destroy_account(tx, ADDRESS)
    commit(fork, spec, tx)
    for key in (KEY, OTHER_KEY):
        assert tracker.get_storage(tx, ADDRESS, key) == U256(0)
        assert tracker.get_storage_original(tx, ADDRESS, key) == U256(0)

    tracker.set_account(tx, ADDRESS, Account(Uint(1), U256(0), CODE_HASHES[0]))
    tracker.set_storage(tx, ADDRESS, KEY, U256(9))
    commit(fork, spec, tx)
    assert tracker.get_storage(tx, ADDRESS, KEY) == U256(9)
    assert tracker.get_storage_original(tx, ADDRESS, KEY) == U256(9)
    for key in (OTHER_KEY, untouched):
        assert tracker.get_storage(tx, ADDRESS, key) == U256(0)
    diff = tracker.extract_block_diff(tx.parent)
    assert diff.storage_clears == {ADDRESS}
    assert diff.storage_changes == {ADDRESS: {KEY: U256(9)}}

    tracker.destroy_account(tx, ADDRESS)
    commit(fork, spec, tx)
    for key in (KEY, untouched):
        assert tracker.get_storage(tx, ADDRESS, key) == U256(0)
    diff = tracker.extract_block_diff(tx.parent)
    assert diff.storage_clears == {ADDRESS}
    assert ADDRESS not in diff.storage_changes


@targets(
    "state_tracker.destroy_account",
    "state_tracker.extract_block_diff",
    "state_tracker.get_storage",
    "state_tracker.incorporate_tx_into_block",
    "state_tracker.set_storage",
)
def test_an_account_made_again_keeps_only_its_new_storage(
    fork: Fork, spec: Hardfork, tracker: ModuleType
) -> None:
    """
    An account destroyed and made again in one transaction holds only the
    slots written since, before the transaction is committed and after.
    The block's diff carries its clear and its new slot, apart from an
    account that was only written and one that was deleted.
    """
    tx = transaction_over(tracker, {KEY: 5, OTHER_KEY: 3})
    tracker.set_storage(tx, ADDRESS, OTHER_KEY, U256(7))
    tracker.destroy_account(tx, ADDRESS)
    assert tracker.get_storage(tx, ADDRESS, OTHER_KEY) == U256(0)

    remade = Account(Uint(1), U256(0), CODE_HASHES[0])
    tracker.set_account(tx, ADDRESS, remade)
    tracker.set_storage(tx, ADDRESS, KEY, U256(9))
    written, deleted = ADDRESSES[1], ADDRESSES[2]
    tracker.set_account(tx, written, remade)
    tracker.set_storage(tx, written, KEY, U256(4))
    tracker.set_account(tx, deleted, remade)
    tracker.destroy_account(tx, deleted)
    for committed in (False, True):
        if committed:
            commit(fork, spec, tx)
        assert tracker.get_storage(tx, ADDRESS, KEY) == U256(9)
        assert tracker.get_storage(tx, ADDRESS, OTHER_KEY) == U256(0)

    diff = tracker.extract_block_diff(tx.parent)
    assert diff.storage_clears == {ADDRESS, deleted}
    assert diff.storage_changes == {
        ADDRESS: {KEY: U256(9)},
        written: {KEY: U256(4)},
    }
    assert diff.account_changes == {
        ADDRESS: remade,
        written: remade,
        deleted: None,
    }


@targets(
    "state_tracker.get_storage",
    "state_tracker.incorporate_tx_into_block",
    "state_tracker.set_storage",
)
def test_a_block_keeps_the_slots_of_every_transaction(
    fork: Fork, spec: Hardfork, tracker: ModuleType
) -> None:
    """
    A slot one transaction wrote keeps its value while later transactions
    write other slots of the account, one or two at a time or to zero,
    and takes the value of the last transaction that wrote it.
    """
    third_key = KEYS[2]
    tx = transaction_over(tracker, {})
    writes = [
        {KEY: 1},
        {OTHER_KEY: 2, third_key: 3},
        {KEY: 4},
        {OTHER_KEY: 0},
    ]
    expected = dict.fromkeys((KEY, OTHER_KEY, third_key), 0)
    for slots in writes:
        for key, value in slots.items():
            tracker.set_storage(tx, ADDRESS, key, U256(value))
        commit(fork, spec, tx)
        expected.update(slots)
        for key, value in expected.items():
            assert tracker.get_storage(tx, ADDRESS, key) == U256(value)


@targets(
    "state_tracker.get_storage_original",
    "state_tracker.incorporate_tx_into_block",
    "state_tracker.mark_account_created",
)
def test_created_mark_ends_with_the_transaction(
    fork: Fork, spec: Hardfork, tracker: ModuleType
) -> None:
    """
    An account marked as created has no original storage until the
    transaction is committed, and the next one sees what the slot holds.
    """
    tx = transaction_over(tracker, {KEY: 5})
    assert tracker.get_storage_original(tx, ADDRESS, KEY) == U256(5)
    tracker.mark_account_created(tx, ADDRESS)
    assert tracker.get_storage_original(tx, ADDRESS, KEY) == U256(0)
    commit(fork, spec, tx)
    assert tracker.get_storage_original(tx, ADDRESS, KEY) == U256(5)


@targets(
    "state_tracker.copy_tx_state",
    "state_tracker.get_transient_storage",
    "state_tracker.incorporate_tx_into_block",
    "state_tracker.restore_tx_state",
    "state_tracker.set_transient_storage",
)
def test_transient_storage_ends_with_the_transaction(
    fork: Fork, spec: Hardfork, tracker: ModuleType
) -> None:
    """
    A rollback restores the transient values of its snapshot, and none
    outlives the transaction (EIP-1153).
    """
    tx = transaction_over(tracker, {})
    tracker.set_transient_storage(tx, ADDRESS, KEY, U256(1))
    snapshot = tracker.copy_tx_state(tx)
    tracker.set_transient_storage(tx, ADDRESS, KEY, U256(2))
    tracker.set_transient_storage(tx, ADDRESS, OTHER_KEY, U256(3))
    tracker.restore_tx_state(tx, snapshot)
    assert tracker.get_transient_storage(tx, ADDRESS, KEY) == U256(1)
    assert tracker.get_transient_storage(tx, ADDRESS, OTHER_KEY) == U256(0)
    commit(fork, spec, tx)
    assert tracker.get_transient_storage(tx, ADDRESS, KEY) == U256(0)


@targets("state_tracker.get_code", "state_tracker.set_code")
def test_code_is_found_in_later_transactions(
    fork: Fork, spec: Hardfork, tracker: ModuleType
) -> None:
    """Code set by one transaction is found by its hash in the next."""
    tx = transaction_over(tracker, {})
    code = Bytes(NEW_CODES[0])
    tracker.set_code(tx, ADDRESS, code)
    assert tracker.get_code(tx, keccak256(code)) == code
    commit(fork, spec, tx)
    assert tracker.get_code(tx, keccak256(code)) == code


@requires(records_reads)
@targets("state_tracker.destroy_account", "state_tracker.set_storage")
def test_destroyed_writes_stay_recorded_as_reads(tracker: ModuleType) -> None:
    """
    A slot written without being read, by an account the transaction then
    destroys, is still recorded as read: EIP-7928 lists the storage keys a
    destroyed contract modified.
    """
    tx = transaction_over(tracker, {})
    tracker.set_storage(tx, ADDRESS, KEY, U256(1))
    assert (ADDRESS, KEY) not in tx.storage_reads
    tracker.destroy_account(tx, ADDRESS)
    assert tx.storage_reads == {(ADDRESS, KEY)}


@requires(records_reads)
@targets(
    "state_tracker.copy_tx_state",
    "state_tracker.get_account_optional",
    "state_tracker.get_pre_state_account",
    "state_tracker.get_storage",
    "state_tracker.restore_tx_state",
)
def test_reads_inside_a_reverted_call_stay_recorded(
    tracker: ModuleType,
) -> None:
    """
    An account and a slot first written and then read inside a call that
    rolls back are recorded as read, and so is an account only read as it
    was before the transaction (EIP-7928: a reverted call's accesses stay).
    """
    written, only_read = ADDRESSES[1], ADDRESSES[2]
    tx = transaction_over(tracker, {})
    snapshot = tracker.copy_tx_state(tx)
    account = Account(Uint(1), U256(0), CODE_HASHES[0])
    tracker.set_account(tx, written, account)
    assert written not in tx.account_reads
    tracker.get_account_optional(tx, written)
    tracker.set_storage(tx, ADDRESS, KEY, U256(1))
    tracker.get_storage(tx, ADDRESS, KEY)
    tracker.get_pre_state_account(tx, only_read)
    tracker.restore_tx_state(tx, snapshot)
    assert tx.account_reads == {written, ADDRESS, only_read}
    assert tx.storage_reads == {(ADDRESS, KEY)}
