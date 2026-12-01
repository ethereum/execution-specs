"""
Properties of what a transaction leaves once its top frame has run.

`process_top_level` sets the top frame up, runs it and reports what the
transaction spent and left: gas, state gas, a refund, logs, accounts to
delete and returned data. The framework prices the gas, and the EIP each
test names says what the state and the report have to hold.
"""

from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Tuple

import pytest
from execution_testing import (
    Bytecode,
    Op,
    RecipientType,
    ceiling_division,
    compute_create_address,
)
from execution_testing.forks import Fork
from hypothesis import given

from ethereum.crypto.hash import keccak256
from ethereum.state import EMPTY_CODE_HASH, Address
from ethereum_spec_tools.forks import Hardfork

from .forks import requires, targets
from .strategies import DELEGATION_PREFIX, ints
from .top_level import (
    AMPLE_GAS,
    AUTHORIZES,
    DELEGATE,
    LISTED,
    RECIPIENT,
    SENDER,
    SIGNER,
    Ran,
    run,
)

pytestmark = requires(lambda fork: fork.is_eip_enabled(2780))

SOME_GAS = 1000
# What a transfer moves, and what its sender keeps or its recipient held.
moved = ints(2**128).map(lambda amount: amount + 1)
kept = ints(2**128)

# EIP-7708: who logs a transfer of value, and the event it logs.
TRANSFER_LOGGER = Address(bytes.fromhex("ff" * 19 + "fe"))
TRANSFER = keccak256(b"Transfer(address,address,uint256)")
DELEGATION = keccak256(DELEGATION_PREFIX + DELEGATE)


# What a transaction that fails reports beyond its error and its data.
NOTHING: Tuple[Any, ...] = ((), set(), 0)


def failed_with(spec: Hardfork, ran: Ran, name: str) -> bool:
    """Tell whether a transaction failed with the exception `name`."""
    failure = getattr(spec.module("vm.exceptions"), name)
    return isinstance(ran.output.error, failure)


def transfer_logs(
    fork: Fork, value: int, to: bytes = RECIPIENT
) -> List[Tuple[Any, ...]]:
    """Return the logs EIP-7708 has a transfer of `value` leave, if any."""
    if value == 0 or not fork.is_eip_enabled(7708):
        return []
    topics = [TRANSFER, SENDER.rjust(32, b"\x00"), to.rjust(32, b"\x00")]
    return [(TRANSFER_LOGGER, topics, value.to_bytes(32, "big"))]


def top_frame_gas(fork: Fork, **described: Any) -> Tuple[int, int]:
    """Return the gas and the state gas the framework prices a set up at."""
    return (
        fork.transaction_top_frame_execution_gas(**described),
        fork.transaction_top_frame_state_gas(**described),
    )


# A write to a slot that held nothing, which costs state gas, and the
# write that undoes it, which earns a refund.
WRITES = Op.SSTORE(
    key=1, value=1, key_warm=False, original_value=0, new_value=1
)
UNWRITES = Op.SSTORE(
    key=1,
    value=0,
    key_warm=True,
    original_value=0,
    current_value=1,
    new_value=0,
)
# Code that creates an account that destroys itself, from what it leaves
# in memory.
DESTROYS_ITSELF = Op.SELFDESTRUCT(address=0)
IN_MEMORY = bytes(DESTROYS_ITSELF).rjust(32, b"\x00")
CREATES_A_CHILD = Op.MSTORE(0, IN_MEMORY, new_memory_size=32) + Op.CREATE(
    value=0,
    offset=32 - len(DESTROYS_ITSELF),
    size=len(DESTROYS_ITSELF),
    init_code_size=len(DESTROYS_ITSELF),
)


@dataclass(frozen=True)
class Ending:
    """How a transaction that sends value ends."""

    code: Optional[Bytecode] = None
    """What the recipient runs, or None where nothing runs."""
    fails_with: Optional[str] = None
    authorized: bool = False
    one_gas_short: bool = False
    creates: bool = False


# Code that writes a slot and then gives up.
GIVES_UP = WRITES + Op.REVERT(offset=0, size=0)
ENDINGS = {
    "nothing_runs": Ending(),
    "nothing_runs_after_an_authorization": Ending(authorized=True),
    "one_gas_short": Ending(fails_with="OutOfGasError", one_gas_short=True),
    "short_after_an_authorization": Ending(
        fails_with="OutOfGasError", one_gas_short=True, authorized=True
    ),
    "collides": Ending(fails_with="AddressCollision", creates=True),
    "code_reverts": Ending(GIVES_UP, "Revert"),
    "code_halts": Ending(WRITES + Op.INVALID, "InvalidOpcode"),
    "reverts_after_an_authorization": Ending(
        GIVES_UP, "Revert", authorized=True
    ),
}


@targets("vm.interpreter.process_top_level")
@pytest.mark.parametrize("name", sorted(ENDINGS))
@given(value=moved, keeps=kept)
def test_top_level_settles_what_the_transaction_spent(
    fork: Fork, spec: Hardfork, name: str, value: int, keeps: int
) -> None:
    """
    EIP-8037: a transaction hands back the gas it did not execute on and
    what is left of its reservoir, and says how much state gas it used.
    One whose top frame cannot be set up, or whose code fails, used none
    and gets its reservoir back whole, and one that halts keeps no gas.
    """
    ending = ENDINGS[name]
    code = ending.code
    recipient_type = RecipientType.EMPTY_ACCOUNT
    if code is not None or ending.creates:
        recipient_type = RecipientType.CONTRACT
    # The authorization is applied and paid for before the frame pays,
    # or runs short, for the account its value brings into being.
    authorizations = [AUTHORIZES] if ending.authorized else []
    execution_gas, state_gas = top_frame_gas(
        fork,
        sends_value=True,
        recipient_type=recipient_type,
        authorizations=authorizations,
    )
    # A call that sends value to an account it brings into being pays
    # state gas for it; the calls to a contract here pay none.
    makes_account = recipient_type == RecipientType.EMPTY_ACCOUNT
    assert (state_gas > 0) == (makes_account or bool(authorizations))
    slot_cost = code.state_cost(fork) if code is not None else 0
    # Gas to fail with: enough for the code to pay for its write from
    # gas alone, and some for a creation that never starts.
    spare = 2 * code.gas_cost(fork) if code is not None else 0
    if ending.creates:
        spare = SOME_GAS

    sizes = {0, slot_cost // 2, slot_cost, SOME_GAS}
    # Half of it pays for an authorization and not for the account too.
    sizes |= {state_gas // 2, state_gas, 2 * state_gas}
    ran_on = 0
    for reservoir in sorted(sizes):
        grant = execution_gas + max(0, state_gas - reservoir) + spare
        if ending.one_gas_short:
            grant -= 1
        if grant < 0:
            # Nothing to be short of: the reservoir pays for it all.
            continue
        short_after = ending.one_gas_short and ending.authorized
        if short_after and reservoir >= state_gas:
            # With all the state gas in the reservoir, the gas that is
            # one short is the authorization's own, so nothing is
            # applied before the frame fails.
            continue
        ran_on += 1
        ran = run(
            spec,
            recipient_type,
            creates=ending.creates,
            value=value,
            spare_balance=keeps,
            gas_left=grant,
            reservoir=reservoir,
            recipient_code=bytes(code) if code is not None else None,
            authority=(AUTHORIZES, True) if authorizations else None,
        )
        output = ran.output

        authorities = [ran.account(SIGNER) for _ in authorizations]
        assert output.return_data == b""
        if ending.fails_with is None:
            assert output.error is None
            # What an authorization cost counts, whichever pool paid.
            assert ran.left() == (0, max(0, reservoir - state_gas))
            assert output.state_gas_used == state_gas
            for authority in authorities:
                assert int(authority.nonce) == 1
                assert authority.code_hash == DELEGATION
            # The value moves, and EIP-7708 has the system address log
            # it as a transfer from the sender to the recipient.
            assert ran.held() == [keeps, value]
            assert ran.logs() == transfer_logs(fork, value)
            assert output.accounts_to_delete == set()
            assert int(output.refund_counter) == 0
            continue
        assert failed_with(spec, ran, ending.fails_with), repr(output.error)
        reverts = ending.fails_with == "Revert"
        left = 0
        if reverts:
            assert code is not None
            left = spare - code.execution_cost(fork)
        # EIP-7702: an authorization outlives code that fails, with the
        # state gas it cost. Everything else comes back.
        outlives = reverts and ending.authorized
        spent = state_gas if outlives else 0
        assert ran.left() == (left, max(0, reservoir - spent)), reservoir
        assert output.state_gas_used == spent
        assert ran.reported() == NOTHING
        # The value stays with the sender.
        before = 1 if recipient_type == RecipientType.CONTRACT else 0
        assert ran.held() == [value + keeps, before]
        for authority in authorities:
            if outlives:
                assert int(authority.nonce) == 1
                assert authority.code_hash != EMPTY_CODE_HASH
                continue
            # What the set up changed is undone with it.
            assert int(authority.nonce) == 0
            assert authority.code_hash == EMPTY_CODE_HASH
    assert ran_on > 1


# Code that leaves one of everything a transaction reports: a refund for
# a slot it clears, a log of what it holds, and an account to delete,
# which is one it creates and that destroys itself. What it puts in
# memory to create the account is also what it returns.
CLEARED_SLOT = 2
CLEARS = Op.SSTORE(
    key=CLEARED_SLOT,
    value=0,
    key_warm=False,
    original_value=1,
    current_value=1,
    new_value=0,
)
LOGS_ITS_BALANCE = Op.LOG1(offset=0, size=0, topic_1=Op.SELFBALANCE)
LEAVES_ITS_MARK = CLEARS + LOGS_ITS_BALANCE + CREATES_A_CHILD
LAST_WORDS: Dict[str, Bytecode] = {
    "returns": Op.RETURN(offset=0, size=32),
    "reverts": Op.REVERT(offset=0, size=32),
    "halts": Op.INVALID,
}


def balance_log(address: bytes, balance: int) -> Tuple[Any, ...]:
    """Return the log `LOGS_ITS_BALANCE` leaves."""
    return (address, [balance.to_bytes(32, "big")], b"")


@targets("vm.interpreter.process_top_level")
@pytest.mark.parametrize("ending", sorted(LAST_WORDS))
@given(value=moved, spare=kept, holds=kept)
def test_top_level_reports_what_the_code_left(
    fork: Fork, spec: Hardfork, ending: str, value: int, spare: int, holds: int
) -> None:
    """
    A transaction whose code succeeds moves its value before the code
    runs, spends the gas the framework prices and reports the refund it
    earned, its logs, the accounts it destroyed and the data it
    returned. One whose code fails moves nothing and reports none of them
    but the data a revert returned, and keeps the authorization it
    applied, with the state gas that cost.
    """
    code = LEAVES_ITS_MARK + LAST_WORDS[ending]
    set_up, authorized = top_frame_gas(
        fork,
        recipient_type=RecipientType.CONTRACT,
        authorizations=[AUTHORIZES],
    )
    assert authorized > 0
    ran_on = (
        set_up
        + code.execution_cost(fork)
        + DESTROYS_ITSELF.execution_cost(fork)
    )
    state_gas = authorized + code.state_cost(fork)
    # The reservoir pays for all the state gas, for part of the
    # authorization's, or for none.
    gas_left = {}
    for reservoir in (AMPLE_GAS, authorized // 2, 0):
        ran = run(
            spec,
            RecipientType.CONTRACT,
            value=value,
            spare_balance=spare,
            recipient_balance=holds,
            reservoir=reservoir,
            recipient_code=bytes(code),
            recipient_storage={CLEARED_SLOT: 1},
            authority=(AUTHORIZES, True),
        )
        output = ran.output

        # EIP-7702: a delegation outlives code that fails.
        authority = ran.account(SIGNER)
        assert (int(authority.nonce), authority.code_hash) == (1, DELEGATION)
        if ending == "returns":
            assert output.error is None
            assert output.return_data == IN_MEMORY
            assert int(output.refund_counter) == CLEARS.refund(fork) > 0
            # The value is there, and logged, by the time the code runs.
            assert ran.logs() == [
                *transfer_logs(fork, value),
                balance_log(RECIPIENT, holds + value),
            ]
            assert ran.held() == [spare, holds + value]
            created = compute_create_address(address=RECIPIENT, nonce=0)
            assert output.accounts_to_delete == {Address(created)}
            assert output.state_gas_used == state_gas
            spilled = max(0, state_gas - reservoir)
            assert ran.left() == (
                AMPLE_GAS - ran_on - spilled,
                max(0, reservoir - state_gas),
            )
            assert ran.slot(CLEARED_SLOT) == 0
            continue
        assert output.error is not None
        returned = IN_MEMORY if ending == "reverts" else b""
        assert output.return_data == returned
        assert ran.reported() == NOTHING
        assert ran.held() == [value + spare, holds]
        # The authorization's state gas stays spent, whichever pool paid
        # for it, and the code's comes back.
        assert output.state_gas_used == authorized
        assert int(output.state_gas_left) == max(0, reservoir - authorized)
        assert (int(output.gas_left) > 0) == (ending == "reverts")
        gas_left[reservoir] = int(output.gas_left)
        assert ran.slot(CLEARED_SLOT) == 1
    if ending == "reverts":
        # What the reservoir did not pay of the authorization, gas did,
        # and a revert gives none of that back.
        assert gas_left[AMPLE_GAS] - gas_left[0] == authorized
        paid = authorized - authorized // 2
        assert gas_left[AMPLE_GAS] - gas_left[authorized // 2] == paid


# Code of more than one word, which a creation leaves at its address.
DEPLOYED = bytes(Op.JUMPDEST * 31 + Op.STOP) + bytes(8)
DEPOSITS = (
    WRITES
    + Op.MSTORE(0, DEPLOYED[:32], new_memory_size=32)
    + Op.RETURN(
        offset=0,
        size=len(DEPLOYED),
        old_memory_size=32,
        new_memory_size=64,
        code_deposit_size=len(DEPLOYED),
    )
)


def creation_gas(
    fork: Fork, init_code: Bytecode, *, fresh: bool
) -> Tuple[int, int]:
    """
    Return the gas and the state gas a creation that succeeds spends.

    The framework prices a creation for a fresh target. An address that
    already has an account pays for no new one.
    """
    set_up, new_account = top_frame_gas(fork, contract_creation=True)
    state_gas = init_code.state_cost(fork) + (new_account if fresh else 0)
    return set_up + init_code.execution_cost(fork), state_gas


@targets("vm.interpreter.process_top_level")
@pytest.mark.parametrize("gas_side", ["exact", "one_short"])
@pytest.mark.parametrize("reservoir", ["funded", "one_short", "empty"])
@pytest.mark.parametrize("target", ["fresh", "funded"])
@given(value=kept, spare=kept, funds=moved)
def test_top_level_creation_deposits_its_code(
    fork: Fork,
    spec: Hardfork,
    gas_side: str,
    reservoir: str,
    target: str,
    value: int,
    spare: int,
    funds: int,
) -> None:
    """
    A creation runs its data as init code, leaves what that returns as
    the new account's code beside the storage it wrote, the value it
    was sent and what its address already held, and pays state gas for
    the account, the slot and each byte of the code, from gas where the
    reservoir falls short. On one gas less it leaves no code and moves no
    value.
    """
    deposit = fork.code_deposit_state_gas(code_size=len(DEPLOYED))
    assert DEPOSITS.state_cost(fork) == deposit + WRITES.state_cost(fork)
    recipient_type = RecipientType.EMPTY_ACCOUNT
    before = 0
    if target == "funded":
        recipient_type, before = RecipientType.EOA, funds
    gas, state_gas = creation_gas(fork, DEPOSITS, fresh=target == "fresh")
    funded = {"funded": state_gas, "one_short": state_gas - 1, "empty": 0}[
        reservoir
    ]
    gas += state_gas - funded
    ran = run(
        spec,
        recipient_type,
        creates=True,
        value=value,
        spare_balance=spare,
        recipient_balance=before,
        gas_left=gas - (gas_side == "one_short"),
        reservoir=funded,
        payload=bytes(DEPOSITS),
    )
    output = ran.output

    created = ran.account()
    if gas_side == "one_short":
        assert failed_with(spec, ran, "OutOfGasError")
        assert (int(created.nonce), created.code_hash) == (0, EMPTY_CODE_HASH)
        assert ran.slot() == 0
        assert output.state_gas_used == 0
        assert ran.left() == (0, funded)
        assert ran.held() == [value + spare, before]
        assert output.logs == ()
        return
    assert output.error is None
    assert ran.held() == [spare, before + value]
    assert ran.logs() == transfer_logs(fork, value)
    # EIP-161: a new contract starts with a nonce of one. The sender's
    # is not the frame's to change.
    assert int(created.nonce) == 1
    assert int(ran.account(SENDER).nonce) == 1
    assert created.code_hash == keccak256(DEPLOYED)
    assert ran.slot() == 1
    assert output.return_data == DEPLOYED
    assert output.state_gas_used == state_gas
    assert ran.left() == (0, 0)


# What init code does before it ends: it logs, and writes a slot.
MARKS = Op.LOG0(offset=0, size=0) + WRITES
REVERTED = 0xA11CE
# Why a creation that starts leaves no code.
FAILURES = {
    "reverts": "Revert",
    "halts": "InvalidOpcode",
    "returns_too_much": "OutOfGasError",
    "returns_reserved_code": "InvalidContractPrefix",
}


def returns_code(code: bytes) -> Bytecode:
    """Return init code that logs, writes a slot and returns `code`."""
    stored = range(0, min(len(code), 64), 32)
    stores = sum(
        (
            Op.MSTORE(
                offset,
                code[offset : offset + 32].ljust(32, b"\x00"),
                old_memory_size=offset,
                new_memory_size=offset + 32,
            )
            for offset in stored
        ),
        Bytecode(),
    )
    return (
        MARKS
        + stores
        + Op.RETURN(
            offset=0,
            size=len(code),
            old_memory_size=32 * len(stored),
            new_memory_size=32
            * max(len(stored), ceiling_division(len(code), 32)),
            code_deposit_size=len(code),
        )
    )


def creation_endings(
    fork: Fork,
) -> Dict[str, Tuple[Bytecode, Optional[bytes]]]:
    """
    Return init code for each way a creation ends after it starts, with
    the code it leaves or None where it fails: init code that gives up
    or halts, and code at and past the size limit and with and without
    the first byte EIP-3541 reserves.
    """
    limit = fork.max_code_size()
    reserved = b"\xef\x00"
    return {
        "reverts": (
            MARKS
            + Op.MSTORE(0, REVERTED, new_memory_size=32)
            + Op.REVERT(offset=0, size=32),
            None,
        ),
        "halts": (MARKS + Op.INVALID, None),
        "runs_nothing": (Bytecode(), b""),
        "returns_nothing": (MARKS + Op.STOP, b""),
        "returns_the_most_code": (returns_code(bytes(limit)), bytes(limit)),
        "returns_too_much": (returns_code(bytes(limit + 1)), None),
        "returns_reserved_code": (returns_code(reserved), None),
        "returns_code_that_ends_reserved": (
            returns_code(reserved[::-1]),
            reserved[::-1],
        ),
    }


ENDS = [
    "reverts",
    "halts",
    "runs_nothing",
    "returns_nothing",
    "returns_the_most_code",
    "returns_too_much",
    "returns_reserved_code",
    "returns_code_that_ends_reserved",
]


def room_for_too_much_code(fork: Fork) -> int:
    """
    Return state gas for code one byte past the size limit, so that only
    the limit stands in its way.
    """
    too_much = fork.max_code_size() + 1
    return AMPLE_GAS + 2 * fork.code_deposit_state_gas(code_size=too_much)


@targets("vm.interpreter.process_top_level")
@pytest.mark.parametrize("ending", ENDS)
@given(value=kept, spare=kept)
def test_top_level_creation_leaves_code_or_no_account(
    fork: Fork, spec: Hardfork, ending: str, value: int, spare: int
) -> None:
    """
    A creation whose init code fails, or returns code no account may
    hold, leaves nothing at its address, not the value it was sent nor
    the slot its init code wrote, uses no state gas and reports nothing
    else but the data a revert returned. Code at the size limit, or with
    the reserved byte anywhere but first, is deposited, for the gas the
    framework prices.
    """
    init_code, code = creation_endings(fork)[ending]
    assert set(creation_endings(fork)) == set(ENDS)
    reservoir = room_for_too_much_code(fork)
    ran = run(
        spec,
        creates=True,
        value=value,
        spare_balance=spare,
        reservoir=reservoir,
        payload=bytes(init_code),
    )
    output = ran.output

    created = ran.account()
    assert output.accounts_to_delete == set()
    assert int(output.refund_counter) == 0
    ran_on, state_gas = creation_gas(fork, init_code, fresh=True)
    if code is not None:
        assert output.error is None
        assert (int(created.nonce), created.code_hash) == (1, keccak256(code))
        marks = init_code != Bytecode()
        assert ran.slot() == int(marks)
        assert ran.held() == [spare, value]
        assert ran.logs() == [
            *transfer_logs(fork, value),
            *([(RECIPIENT, [], b"")] if marks else []),
        ]
        assert output.state_gas_used == state_gas
        assert int(output.state_gas_left) == reservoir - state_gas > 0
        assert int(output.gas_left) == AMPLE_GAS - ran_on > 0
        assert output.return_data == code
        return
    assert failed_with(spec, ran, FAILURES[ending]), repr(output.error)
    assert output.logs == ()
    assert ran.held() == [value + spare, 0]
    returned = REVERTED.to_bytes(32, "big") if ending == "reverts" else b""
    assert output.return_data == returned
    assert (int(created.nonce), created.code_hash) == (0, EMPTY_CODE_HASH)
    assert ran.slot() == 0
    assert output.state_gas_used == 0
    # A revert keeps the gas the init code did not run on.
    left = AMPLE_GAS - ran_on if ending == "reverts" else 0
    assert ran.left() == (left, reservoir)


@targets("vm.interpreter.process_top_level")
def test_top_level_creation_may_destroy_what_it_creates(
    spec: Hardfork,
) -> None:
    """EIP-6780: init code that destroys itself deletes the new account."""
    ran = run(spec, creates=True, payload=bytes(DESTROYS_ITSELF))

    assert ran.output.error is None
    assert ran.output.accounts_to_delete == {RECIPIENT}


# Init code that earns a refund for the slot it writes and clears, and
# creates an account that destroys itself.
EARNS_AND_DESTROYS = WRITES + UNWRITES + CREATES_A_CHILD


@targets("vm.interpreter.process_top_level")
def test_top_level_creation_reports_what_its_init_code_left(
    fork: Fork, spec: Hardfork
) -> None:
    """
    A creation reports the refund its init code earned and the accounts
    it destroyed, as a call does.
    """
    init_code = EARNS_AND_DESTROYS + Op.STOP
    ran = run(spec, creates=True, payload=bytes(init_code))
    output = ran.output

    assert output.error is None
    # The state gas the slot cost goes back to the reservoir, not here.
    returned = UNWRITES.state_refund(fork)
    assert int(output.refund_counter) == UNWRITES.refund(fork) - returned > 0
    _, state_gas = creation_gas(fork, init_code, fresh=True)
    assert output.state_gas_used == state_gas - returned
    assert int(output.state_gas_left) == AMPLE_GAS - state_gas + returned
    # EIP-161: the new contract's nonce was one when it created.
    destroyed = compute_create_address(address=RECIPIENT, nonce=1)
    assert output.accounts_to_delete == {Address(destroyed)}


# How init code that has earned a refund and destroyed an account fails.
FAILS = {
    "reverts": Op.REVERT(offset=0, size=0),
    "halts": Op.INVALID,
    "returns_too_much": None,
    "returns_reserved_code": Op.MSTORE8(0, 0xEF) + Op.RETURN(offset=0, size=1),
}


@targets("vm.interpreter.process_top_level")
@pytest.mark.parametrize("ending", sorted(FAILS))
@pytest.mark.parametrize("target", ["fresh", "funded"])
@given(value=kept, spare=kept, funds=moved)
def test_top_level_creation_that_fails_reports_nothing(
    fork: Fork,
    spec: Hardfork,
    ending: str,
    target: str,
    value: int,
    spare: int,
    funds: int,
) -> None:
    """
    A creation that fails after its init code earned a refund and
    destroyed an account reports neither, and leaves its target, new or
    funded, as it was.
    """
    assert set(FAILS) == set(FAILURES)
    last = FAILS[ending]
    if last is None:
        last = Op.RETURN(offset=0, size=fork.max_code_size() + 1)
    recipient_type = RecipientType.EMPTY_ACCOUNT
    before = 0
    if target == "funded":
        recipient_type, before = RecipientType.EOA, funds
    reservoir = room_for_too_much_code(fork)
    ran = run(
        spec,
        recipient_type,
        creates=True,
        value=value,
        spare_balance=spare,
        recipient_balance=before,
        reservoir=reservoir,
        payload=bytes(EARNS_AND_DESTROYS + last),
    )
    output = ran.output

    created = ran.account()
    assert failed_with(spec, ran, FAILURES[ending]), repr(output.error)
    assert ran.reported() == NOTHING
    assert (int(created.nonce), created.code_hash) == (0, EMPTY_CODE_HASH)
    assert ran.held() == [value + spare, before]
    assert output.state_gas_used == 0
    assert int(output.state_gas_left) == reservoir


IDENTITY = Address((4).to_bytes(20, "big"))
# A precompile that fails on input of the wrong length.
PAIRING = Address((8).to_bytes(20, "big"))


@targets("vm.interpreter.process_top_level")
@pytest.mark.parametrize("reached", ["directly", "through_a_delegation"])
@given(value=kept, spare=kept)
def test_top_level_runs_a_precompile_it_calls(
    fork: Fork, spec: Hardfork, reached: str, value: int, spare: int
) -> None:
    """
    A transaction to a precompile runs it, and moves its value there as
    to any account. EIP-7702: one to an account that delegates to a
    precompile runs no code, for the gas of a warm delegate. Either way
    it spends the gas the framework prices.
    """
    assert IDENTITY in [Address(address) for address in fork.precompiles()]
    delegates = reached == "through_a_delegation"
    # The precompile's address has no account, and the one that
    # delegates has, with one wei.
    recipient_type = RecipientType.EMPTY_ACCOUNT
    target, before = IDENTITY, 0
    if delegates:
        recipient_type = RecipientType.DELEGATION_7702
        target, before = RECIPIENT, 1
    ran = run(
        spec,
        recipient_type,
        value=value,
        spare_balance=spare,
        payload=bytes(DEPLOYED),
        recipient_code=DELEGATION_PREFIX + IDENTITY if delegates else None,
        recipient=target,
    )
    output = ran.output

    assert output.error is None
    assert output.return_data == (b"" if delegates else DEPLOYED)
    assert ran.held(target) == [spare, before + value]
    assert ran.logs() == transfer_logs(fork, value, target)
    ran_on = fork.transaction_top_frame_execution_gas(
        sends_value=value > 0,
        recipient_type=recipient_type,
        delegation_warm=True,
    )
    state_gas = fork.transaction_top_frame_state_gas(
        sends_value=value > 0, recipient_type=recipient_type
    )
    if not delegates:
        costs = fork.gas_costs()
        words = ceiling_division(len(DEPLOYED), 32)
        ran_on += costs.PRECOMPILE_IDENTITY_BASE
        ran_on += costs.PRECOMPILE_IDENTITY_PER_WORD * words
    assert output.state_gas_used == state_gas
    assert int(output.gas_left) == AMPLE_GAS - ran_on


# Delegated code that jumps over a byte, writes a slot and logs what
# its account holds.
JUMPS = Op.JUMP(3) + Op.JUMPDEST
RUNS = JUMPS + WRITES + LOGS_ITS_BALANCE
DELEGATED = {
    "stops": bytes(RUNS + Op.STOP),
    "reverts": bytes(RUNS + Op.REVERT(offset=0, size=0)),
    "halts": bytes(RUNS + Op.INVALID),
    # EIP-7702: a delegation is followed once, so a delegate that holds
    # a delegation itself runs its reserved first byte.
    "delegates_again": DELEGATION_PREFIX + LISTED,
    "has_no_account": None,
}


@targets("vm.interpreter.process_top_level")
@pytest.mark.parametrize("delegate", sorted(DELEGATED))
@given(value=moved, spare=kept, holds=kept)
def test_top_level_runs_delegated_code_as_the_recipient(
    fork: Fork,
    spec: Hardfork,
    delegate: str,
    value: int,
    spare: int,
    holds: int,
) -> None:
    """
    EIP-7702: a transaction to an account that delegates runs the
    delegate's code on the recipient's balance and storage. The value
    goes to the recipient, which is the account that has to exist, and
    code that fails leaves nothing behind.
    """
    assert bytes(JUMPS)[3:] == bytes(Op.JUMPDEST)
    ran = run(
        spec,
        RecipientType.DELEGATION_7702,
        value=value,
        spare_balance=spare,
        recipient_balance=holds,
        delegate_code=DELEGATED[delegate],
    )
    output = ran.output

    assert int(ran.account(DELEGATE).balance) == 0
    assert ran.slot(address=DELEGATE) == 0
    if delegate in ("stops", "has_no_account"):
        runs = delegate == "stops"
        assert output.error is None
        assert ran.held() == [spare, holds + value]
        code_logs = [balance_log(RECIPIENT, holds + value)]
        assert ran.logs() == [
            *transfer_logs(fork, value),
            *(code_logs if runs else []),
        ]
        assert ran.slot() == int(runs)
        slot_cost = WRITES.state_cost(fork) if runs else 0
        assert output.state_gas_used == slot_cost
        return
    assert output.error is not None
    assert ran.held() == [value + spare, holds]
    assert output.logs == ()
    assert ran.slot() == 0
    assert output.state_gas_used == 0
    assert (int(output.gas_left) > 0) == (delegate == "reverts")


@targets("vm.interpreter.process_top_level")
@pytest.mark.parametrize("authority", ["exists", "is_new"])
@given(value=moved, spare=kept)
def test_top_level_applies_authorizations_before_it_reads_the_recipient(
    fork: Fork, spec: Hardfork, authority: str, value: int, spare: int
) -> None:
    """
    EIP-7702: a transaction sent to the account one of its
    authorizations sets up runs the code that account now delegates to,
    and pays for the account once, in the authorization.
    """
    exists = authority == "exists"
    authorization = AUTHORIZES.copy(creates_account=not exists)
    ran = run(
        spec,
        value=value,
        spare_balance=spare,
        authority=(authorization, exists),
        recipient=SIGNER,
        delegate_code=DELEGATED["stops"],
    )

    assert ran.output.error is None
    holds = int(exists) + value
    assert ran.held(SIGNER) == [spare, holds]
    assert ran.logs() == [
        *transfer_logs(fork, value, SIGNER),
        balance_log(SIGNER, holds),
    ]
    _, state_gas = top_frame_gas(
        fork,
        sends_value=True,
        recipient_type=RecipientType.DELEGATION_7702,
        authorizations=[authorization],
    )
    assert ran.output.state_gas_used == state_gas + WRITES.state_cost(fork)


@targets("vm.interpreter.process_top_level")
@pytest.mark.parametrize("fails_in", ["a_precompile", "a_second_delegation"])
def test_top_level_failure_keeps_only_the_authorization(
    fork: Fork, spec: Hardfork, fails_in: str
) -> None:
    """
    EIP-7702: a frame that fails after the transaction's authorization
    applied keeps the authorization and the state gas it cost, and gives
    back the state gas for the account its value would have made. The
    reserved byte of a delegate's own delegation fails in the frame, not
    before it.
    """
    assert PAIRING in [Address(address) for address in fork.precompiles()]
    described: Dict[str, Any] = {"recipient": PAIRING, "payload": b"\x01"}
    recipient_type = RecipientType.EMPTY_ACCOUNT
    if fails_in == "a_second_delegation":
        recipient_type = RecipientType.DELEGATION_7702
        described = {"delegate_code": DELEGATED["delegates_again"]}
    ran = run(
        spec,
        recipient_type,
        value=1,
        authority=(AUTHORIZES, True),
        **described,
    )

    assert ran.output.error is not None
    signer = ran.account(SIGNER)
    assert (int(signer.nonce), signer.code_hash) == (1, DELEGATION)
    _, authorized = top_frame_gas(fork, authorizations=[AUTHORIZES])
    assert ran.output.state_gas_used == authorized
