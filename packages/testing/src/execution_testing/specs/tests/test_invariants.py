"""Tests for the chain invariants checked on filled blocks."""

import pickle
from typing import Any, Callable, Dict, List, Optional

import pytest

from execution_testing.base_types import Address, Bytes, Hash
from execution_testing.client_clis import Result
from execution_testing.client_clis.cli_types import OpcodeCount
from execution_testing.evm_tools.t8n.evm_trace.bal_witness import BalWitness
from execution_testing.forks import (
    Amsterdam,
    Bogota,
    Cancun,
    Fork,
    Osaka,
    Shanghai,
)
from execution_testing.test_types import (
    EOA,
    Account,
    Alloc,
    Frame,
    Transaction,
    TransactionReceipt,
)
from execution_testing.test_types.block_access_list import (
    BalAccountChange,
    BalBalanceChange,
    BalCodeChange,
    BalStorageChange,
    BalStorageSlot,
    BlockAccessList,
)
from execution_testing.vm import Op

from ..invariants import (
    BlockTotals,
    InvariantViolationError,
    check_bal_access_witness,
    check_bal_against_state_diff,
    check_block_invariants,
    check_ether_conservation,
    check_gas_accounting,
    check_nonce_monotonicity,
)

ACCOUNT = Address(0x1234)


def result(
    gas_used: int = 0,
    cumulative: List[int | None] | None = None,
    opcodes: Dict[Op, int] | None = None,
) -> Result:
    """Return a transition tool result with the fields the checks read."""
    return Result(
        state_root=0,
        transactions_trie=0,
        receipts_root=0,
        logs_hash=0,
        logs_bloom=0,
        receipts=[
            TransactionReceipt(cumulative_gas_used=gas)
            for gas in cumulative or []
        ],
        gas_used=gas_used,
        opcode_count=(
            None if opcodes is None else OpcodeCount.model_validate(opcodes)
        ),
    )


def totals(gas_used: int = 0, receipts_gas_used: int = 0) -> BlockTotals:
    """Return block totals with no fees and no issuance."""
    return BlockTotals(
        gas_limit=30_000_000,
        gas_used=gas_used,
        receipts_gas_used=receipts_gas_used,
        base_fee_per_gas=0,
        blob_gas_used=0,
        blob_gas_price=0,
        issued=0,
    )


def alloc(**account: Any) -> Alloc:
    """Return an allocation holding one account."""
    return Alloc({ACCOUNT: Account(**account)})


def violated(check: Callable[[], None]) -> Optional[InvariantViolationError]:
    """Run a check and return the violation it raised, or `None`."""
    try:
        check()
    except InvariantViolationError as violation:
        return violation
    return None


def name_of(violation: Optional[InvariantViolationError]) -> Optional[str]:
    """Return the invariant a violation names, or `None`."""
    return violation.invariant if violation is not None else None


@pytest.mark.parametrize(
    "gas_used,expected",
    [
        pytest.param(700, None, id="equal"),
        pytest.param(699, "receipt_gas_totals", id="below"),
        pytest.param(701, "receipt_gas_totals", id="above"),
    ],
)
def test_receipts_equal_header_gas_before_eip7778(
    gas_used: int, expected: Optional[str]
) -> None:
    """Before EIP-7778 the last receipt equals the header's gas used."""
    violation = violated(
        lambda: check_gas_accounting(
            Osaka, result(gas_used, [200, 700]), totals(gas_used, 700)
        )
    )
    assert name_of(violation) == expected


RECEIPTS_GAS = 1000
REFUND_QUOTIENT = Amsterdam.max_refund_quotient()
LOWEST_HEADER_GAS = RECEIPTS_GAS // len(Amsterdam.block_gas_dimensions())
HIGHEST_HEADER_GAS = RECEIPTS_GAS * REFUND_QUOTIENT // (REFUND_QUOTIENT - 1)


@pytest.mark.parametrize(
    "gas_used,expected",
    [
        pytest.param(LOWEST_HEADER_GAS, None, id="lowest"),
        pytest.param(
            LOWEST_HEADER_GAS - 1, "receipt_gas_totals", id="below_lowest"
        ),
        pytest.param(HIGHEST_HEADER_GAS, None, id="highest"),
        pytest.param(
            HIGHEST_HEADER_GAS + 1, "receipt_gas_totals", id="above_highest"
        ),
    ],
)
def test_header_gas_bounds_with_two_dimensions(
    gas_used: int, expected: Optional[str]
) -> None:
    """
    With EIP-7778 and EIP-8037 the header lies between the receipts split
    over the gas dimensions and the receipts plus the largest refund.
    """
    violation = violated(
        lambda: check_gas_accounting(
            Amsterdam,
            result(gas_used, [400, RECEIPTS_GAS]),
            totals(gas_used, RECEIPTS_GAS),
        )
    )
    assert name_of(violation) == expected


def test_receipt_without_cumulative_gas() -> None:
    """A receipt missing its cumulative gas is reported, not skipped."""
    violation = violated(
        lambda: check_gas_accounting(
            Osaka, result(700, [200, None, 700]), totals(700, 700)
        )
    )
    assert violation is not None
    assert violation.invariant == "receipt_gas_monotonicity"
    assert violation.message == "receipt 1 has no cumulative gas"


@pytest.mark.parametrize(
    "fork,opcodes,post_balance,expected",
    [
        pytest.param(
            Osaka, {Op.SELFDESTRUCT: 1}, 95, None, id="burn_before_eip8246"
        ),
        pytest.param(Osaka, None, 95, None, id="burn_without_opcode_counts"),
        pytest.param(
            Osaka,
            {},
            95,
            "ether_conservation",
            id="burn_without_selfdestruct",
        ),
        pytest.param(
            Osaka,
            {Op.SELFDESTRUCT: 1},
            105,
            "ether_conservation",
            id="mint_before_eip8246",
        ),
        pytest.param(
            Amsterdam,
            {Op.SELFDESTRUCT: 1},
            95,
            "ether_conservation",
            id="burn_with_eip8246",
        ),
    ],
)
def test_selfdestruct_may_only_burn_before_eip8246(
    fork: Fork,
    opcodes: Dict[Op, int] | None,
    post_balance: int,
    expected: Optional[str],
) -> None:
    """A block that ran SELFDESTRUCT may lose ether only before EIP-8246."""
    violation = violated(
        lambda: check_ether_conservation(
            fork,
            alloc(balance=100),
            alloc(balance=post_balance),
            result(opcodes=opcodes),
            totals(),
        )
    )
    assert name_of(violation) == expected


@pytest.mark.parametrize(
    "fork,opcodes,expected",
    [
        pytest.param(
            Shanghai,
            {},
            "nonce_never_decreases",
            id="without_selfdestruct_before_eip6780",
        ),
        pytest.param(
            Shanghai,
            {Op.SELFDESTRUCT: 1},
            None,
            id="with_selfdestruct_before_eip6780",
        ),
        pytest.param(
            Cancun,
            {Op.SELFDESTRUCT: 1},
            "nonce_never_decreases",
            id="with_selfdestruct_from_eip6780",
        ),
    ],
)
def test_nonce_decreases_only_with_selfdestruct_before_eip6780(
    fork: Fork, opcodes: Dict[Op, int], expected: Optional[str]
) -> None:
    """Only a SELFDESTRUCT before EIP-6780 can lower a nonce."""
    violation = violated(
        lambda: check_nonce_monotonicity(
            fork, alloc(nonce=2), alloc(nonce=0), [], result(opcodes=opcodes)
        )
    )
    assert name_of(violation) == expected


SENDER = EOA(key=1)
NONCE_KEY = 7
NONCE_MANAGER, KEYED_NONCE_SLOT = Bogota.keyed_nonce_slots(
    SENDER, [NONCE_KEY]
)[0]


def frame_tx(*nonce_keys: int) -> Transaction:
    """Return a frame transaction from `SENDER` selecting the nonce keys."""
    return Transaction(
        sender=SENDER,
        frames=[Frame.verify()],
        nonce_keys=list(nonce_keys),
        nonce=0,
    )


def nonce_state(account_nonce: int, sequence: int) -> Alloc:
    """Return the sender at a nonce and the nonce key at a sequence."""
    return Alloc(
        {
            SENDER: Account(nonce=account_nonce),
            NONCE_MANAGER: Account(
                nonce=1,
                storage={KEYED_NONCE_SLOT: sequence} if sequence else {},
            ),
        }
    )


@pytest.mark.parametrize(
    "nonce_keys,transactions,post_nonce,post_sequence,expected",
    [
        pytest.param([], 1, 1, 0, None, id="account_nonce_advanced"),
        pytest.param(
            [], 1, 0, 1, "sender_nonce_advances", id="account_nonce_stuck"
        ),
        pytest.param([NONCE_KEY], 1, 0, 1, None, id="sequence_advanced"),
        pytest.param(
            [NONCE_KEY], 1, 1, 0, "keyed_nonce_advances", id="sequence_stuck"
        ),
        pytest.param([NONCE_KEY], 2, 0, 2, None, id="two_on_one_key"),
        pytest.param(
            [NONCE_KEY],
            2,
            0,
            1,
            "keyed_nonce_advances",
            id="two_on_one_key_one_short",
        ),
    ],
)
def test_accepted_transaction_advances_its_nonce(
    nonce_keys: List[int],
    transactions: int,
    post_nonce: int,
    post_sequence: int,
    expected: Optional[str],
) -> None:
    """
    An accepted transaction advances its sender's account nonce, or with
    EIP-8250 nonce keys each key's sequence instead.
    """
    violation = violated(
        lambda: check_nonce_monotonicity(
            Bogota,
            nonce_state(0, 0),
            nonce_state(post_nonce, post_sequence),
            [frame_tx(*nonce_keys)] * transactions,
            result(),
        )
    )
    assert name_of(violation) == expected


def bal(**changes: Any) -> BlockAccessList:
    """Return a BAL with one account entry."""
    return BlockAccessList([BalAccountChange(address=ACCOUNT, **changes)])


def balances(*values: int) -> List[BalBalanceChange]:
    """Return balance changes at consecutive indices."""
    return [
        BalBalanceChange(block_access_index=index + 1, post_balance=value)
        for index, value in enumerate(values)
    ]


@pytest.mark.parametrize(
    "recorded,expected",
    [
        pytest.param(balances(7), None, id="recorded"),
        pytest.param(balances(9, 7), None, id="recorded_twice"),
        pytest.param([], "bal_state_diff", id="missing"),
        pytest.param(balances(6), "bal_state_diff", id="last_value_differs"),
        pytest.param(balances(5, 7), "bal_state_diff", id="no_op_change"),
    ],
)
def test_bal_balance_against_state_diff(
    recorded: List[BalBalanceChange], expected: Optional[str]
) -> None:
    """A balance going from 5 to 7 must end at 7 with no repeated value."""
    violation = violated(
        lambda: check_bal_against_state_diff(
            alloc(balance=5), alloc(balance=7), bal(balance_changes=recorded)
        )
    )
    assert name_of(violation) == expected


OLD_CODE = Bytes(b"\x60\x00")
NEW_CODE = Bytes(b"\x60\x01")
OTHER_CODE = Bytes(b"\x60\x02")


def code_changes(*codes: Bytes | Hash) -> List[BalCodeChange]:
    """
    Return code changes at consecutive indices, each recording bytecode
    or, given a hash, only that code hash as an EIP-8298 adoption does.
    """
    return [
        BalCodeChange(
            block_access_index=index + 1, new_code=b"", new_code_hash=code
        )
        if isinstance(code, Hash)
        else BalCodeChange(block_access_index=index + 1, new_code=code)
        for index, code in enumerate(codes)
    ]


@pytest.mark.parametrize(
    "recorded,expected",
    [
        pytest.param(code_changes(NEW_CODE), None, id="bytecode"),
        pytest.param(code_changes(NEW_CODE.keccak256()), None, id="adopted"),
        pytest.param(
            code_changes(OTHER_CODE.keccak256(), NEW_CODE),
            None,
            id="adopted_then_bytecode",
        ),
        pytest.param([], "bal_state_diff", id="missing"),
        pytest.param(
            code_changes(OTHER_CODE.keccak256()),
            "bal_state_diff",
            id="adopted_another_code",
        ),
        pytest.param(
            code_changes(OLD_CODE.keccak256(), NEW_CODE),
            "bal_state_diff",
            id="no_op_adoption",
        ),
    ],
)
def test_bal_code_against_state_diff(
    recorded: List[BalCodeChange], expected: Optional[str]
) -> None:
    """
    Code going from one program to another must end at the new one,
    whether an entry records its bytecode or, as an EIP-8298 adoption
    does, only its hash.
    """
    violation = violated(
        lambda: check_bal_against_state_diff(
            alloc(code=OLD_CODE),
            alloc(code=NEW_CODE),
            bal(code_changes=recorded),
        )
    )
    assert name_of(violation) == expected


def test_bal_code_violation_names_the_code_hashes() -> None:
    """A code mismatch is reported by code hash, in hexadecimal."""
    adopted, in_state = OTHER_CODE.keccak256(), NEW_CODE.keccak256()
    violation = violated(
        lambda: check_bal_against_state_diff(
            alloc(code=OLD_CODE),
            alloc(code=NEW_CODE),
            bal(code_changes=code_changes(adopted)),
        )
    )
    assert violation is not None
    assert violation.message == (
        f"{ACCOUNT} code hash last BAL value {adopted.hex()!r} "
        f"!= post-state {in_state.hex()!r}"
    )


@pytest.mark.parametrize(
    "post_storage,expected",
    [
        pytest.param({1: 0}, "bal_state_diff", id="netted_to_zero"),
        pytest.param({}, "bal_state_diff", id="absent_means_zero"),
        pytest.param({1: 1}, None, id="kept"),
    ],
)
def test_bal_storage_no_op_change(
    post_storage: Dict[int, int], expected: Optional[str]
) -> None:
    """A slot recorded as written back to its pre-state value is a no-op."""
    recorded = [
        BalStorageSlot(
            slot=1,
            slot_changes=[
                BalStorageChange(
                    block_access_index=1, post_value=post_storage.get(1, 0)
                )
            ],
        )
    ]
    violation = violated(
        lambda: check_bal_against_state_diff(
            alloc(storage={}),
            alloc(storage=post_storage),
            bal(storage_changes=recorded),
        )
    )
    assert name_of(violation) == expected


@pytest.mark.parametrize(
    "pre_nonce,post_storage,expected",
    [
        pytest.param(0, {}, None, id="storage_only_account_wiped"),
        pytest.param(1, {}, "bal_state_diff", id="account_with_nonce_cleared"),
        pytest.param(
            0,
            {1: 1, 2: 3},
            "bal_state_diff",
            id="storage_only_account_written",
        ),
    ],
)
def test_bal_storage_wipe_of_storage_only_account(
    pre_nonce: int, post_storage: Dict[int, int], expected: Optional[str]
) -> None:
    """
    Deleting a storage-only account wipes its storage, which the BAL
    cannot record, so only that account's storage is exempt, and only
    when it ends empty.
    """
    violation = violated(
        lambda: check_bal_against_state_diff(
            alloc(nonce=pre_nonce, storage={1: 1, 2: 2}),
            alloc(nonce=pre_nonce, storage=post_storage),
            bal(),
        )
    )
    assert name_of(violation) == expected


def test_bal_entry_for_an_account_absent_from_the_state() -> None:
    """A change recorded for an account in neither state is reported."""
    violation = violated(
        lambda: check_bal_against_state_diff(
            Alloc({}), Alloc({}), bal(balance_changes=balances(7))
        )
    )
    assert name_of(violation) == "bal_state_diff"


DROPPED = "accessed but absent from the BAL"
INVENTED = "in the BAL but never accessed"


@pytest.mark.parametrize(
    "listed,expected",
    [
        pytest.param(bal(storage_reads=[1, 2]), None, id="every_started_slot"),
        pytest.param(
            bal(storage_changes=[BalStorageSlot(slot=1, slot_changes=[])]),
            None,
            id="changed_slot",
        ),
        pytest.param(bal(storage_reads=[2]), DROPPED, id="dropped"),
        pytest.param(bal(storage_reads=[1, 9]), INVENTED, id="invented"),
        pytest.param(bal(storage_reads=[9]), DROPPED, id="both_sides"),
    ],
)
def test_bal_slots_between_witness_bounds(
    listed: BlockAccessList, expected: Optional[str]
) -> None:
    """
    Slots 1 and 2 were accessed and only slot 1's access completed, so the
    BAL must list slot 1 and may list slot 2. The dropped slot is reported
    before an invented one.
    """
    account = int.from_bytes(ACCOUNT, "big")
    witness = BalWitness(
        started=frozenset({(account, 1), (account, 2)}),
        ended=frozenset({(account, 1)}),
    )
    violation = violated(lambda: check_bal_access_witness(witness, listed))
    if expected is None:
        assert violation is None
    else:
        assert violation is not None
        assert violation.invariant == "bal_access_witness"
        assert violation.message.partition(" (")[0] == expected


@pytest.mark.parametrize(
    "listed,expected",
    [
        pytest.param(bal(storage_reads=[1, 5]), None, id="listed"),
        pytest.param(bal(storage_reads=[1]), DROPPED, id="dropped"),
        pytest.param(
            bal(storage_reads=[1, 5, 9]), INVENTED, id="another_slot_invented"
        ),
    ],
)
def test_bal_lists_slots_the_protocol_accessed(
    listed: BlockAccessList, expected: Optional[str]
) -> None:
    """
    An instruction accessed slot 1 and the protocol itself slot 5, so the
    BAL must list both though the trace shows only slot 1.
    """
    account = int.from_bytes(ACCOUNT, "big")
    witness = BalWitness(
        started=frozenset({(account, 1)}), ended=frozenset({(account, 1)})
    )
    violation = violated(
        lambda: check_bal_access_witness(
            witness, listed, protocol_accessed={(account, 5)}
        )
    )
    if expected is None:
        assert violation is None
    else:
        assert violation is not None
        assert violation.invariant == "bal_access_witness"
        assert violation.message.partition(" (")[0] == expected


@pytest.mark.parametrize(
    "nonce_keys,expected",
    [
        pytest.param([NONCE_KEY], None, id="selected_by_the_transaction"),
        pytest.param([], "bal_access_witness", id="no_nonce_keys"),
        pytest.param(
            [NONCE_KEY + 1], "bal_access_witness", id="another_key_selected"
        ),
    ],
)
def test_keyed_nonce_slot_needs_no_storage_instruction(
    nonce_keys: List[int], expected: Optional[str]
) -> None:
    """
    A block's access list may hold a keyed nonce slot that no `SLOAD` or
    `SSTORE` touched only when an accepted transaction selects its key.
    """
    advanced = BalStorageSlot(
        slot=KEYED_NONCE_SLOT,
        slot_changes=[BalStorageChange(block_access_index=1, post_value=1)],
    )
    violation = violated(
        lambda: check_block_invariants(
            fork=Bogota,
            pre_alloc=nonce_state(0, 0),
            post_alloc=nonce_state(0, 1),
            result=result(),
            txs=[frame_tx(*nonce_keys)],
            totals=totals(),
            block_access_list=BlockAccessList(
                [
                    BalAccountChange(
                        address=NONCE_MANAGER, storage_changes=[advanced]
                    )
                ]
            ),
            bal_witness=BalWitness(),
            block_access_list_only=True,
        )
    )
    assert name_of(violation) == expected


@pytest.mark.parametrize(
    "pre,post",
    [
        pytest.param({}, {ACCOUNT: Account(balance=1)}, id="created"),
        pytest.param({ACCOUNT: Account(balance=1)}, {}, id="deleted"),
        pytest.param(
            {ACCOUNT: Account(balance=5)},
            {ACCOUNT: Account(balance=7)},
            id="modified",
        ),
    ],
)
def test_bal_state_diff_catches_a_change_with_no_entry(
    pre: Dict[Address, Account | None], post: Dict[Address, Account | None]
) -> None:
    """An account the block changed but the BAL leaves out is a violation."""
    violation = violated(
        lambda: check_bal_against_state_diff(
            Alloc(pre), Alloc(post), BlockAccessList([])
        )
    )
    assert name_of(violation) == "bal_state_diff"


def test_bal_state_diff_catches_a_phantom_change_on_an_untouched_account() -> (
    None
):
    """
    A change the BAL records for an account the block left as it was, the
    same object before and after, is a violation.
    """
    untouched = Account(balance=5)
    violation = violated(
        lambda: check_bal_against_state_diff(
            Alloc({ACCOUNT: untouched}),
            Alloc({ACCOUNT: untouched}),
            bal(balance_changes=balances(7)),
        )
    )
    assert name_of(violation) == "bal_state_diff"


def test_bal_state_diff_names_the_lowest_address_first() -> None:
    """Two accounts break the diff, and the lower address is reported."""
    low, high = Address(0x1), Address(0x2)
    violation = violated(
        lambda: check_bal_against_state_diff(
            Alloc({high: Account(balance=5), low: Account(balance=5)}),
            Alloc({high: Account(balance=7), low: Account(balance=7)}),
            BlockAccessList([]),
        )
    )
    assert violation is not None
    assert violation.message.startswith(str(low))


def test_block_violation_carries_the_block_number() -> None:
    """A block's violation is noted with the block it was found in."""
    over_limit = totals(gas_used=30_000_001, receipts_gas_used=30_000_001)
    violation = violated(
        lambda: check_block_invariants(
            fork=Osaka,
            pre_alloc=alloc(balance=5),
            post_alloc=alloc(balance=5),
            result=result(30_000_001, [30_000_001]),
            txs=[],
            totals=over_limit,
            block_number=3,
        )
    )
    assert name_of(violation) == "gas_used_within_limit"
    assert violation is not None
    assert violation.__notes__ == ["block 3"]


def test_violation_survives_pickling() -> None:
    """A violation crossing a process boundary keeps its fields and text."""
    violation = InvariantViolationError(invariant="x", message="off by 1")
    restored = pickle.loads(pickle.dumps(violation))
    assert (restored.invariant, restored.message) == ("x", "off by 1")
    assert str(restored) == "[x] off by 1"
