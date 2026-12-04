"""
Tests for [EIP-8250: Keyed Nonces for Frame Transactions](https://eips.ethereum.org/EIPS/eip-8250).

The empty key set selects the sender's account nonce, and every key,
zero included, selects a sequence in the `NONCE_MANAGER` storage. The payment-scoped
`APPROVE` consumes the selected domains and charges one storage slot
creation of state gas per keyed domain used for the first time.
"""  # noqa: E501

from typing import Callable, Dict, List, Optional, Tuple

import pytest
from execution_testing import (
    EOA,
    Account,
    Address,
    Alloc,
    Bytecode,
    Bytes,
    CodeGasMeasure,
    Conditional,
    Environment,
    Fork,
    Frame,
    FrameReceipt,
    Op,
    StateTestFiller,
    Storage,
    Transaction,
    TransactionException,
    TransactionReceipt,
    TransactionTestFiller,
    compute_create_address,
)

from ..eip8141_frame_transactions.spec import Spec as Spec8141
from .helpers import (
    NONCE_KEY,
    OTHER_KEY,
    keyed_nonce_access_cost,
    keyed_nonce_first_use,
    nonce_field_calldata,
    nonce_manager_with_slots,
    used_key_slots,
    verify_only_tx_gas_used,
)
from .spec import Spec, keyed_nonce_slot, nonce_keys_hash, ref_spec_8250

REFERENCE_SPEC_GIT_PATH = ref_spec_8250.git_path
REFERENCE_SPEC_VERSION = ref_spec_8250.version

pytestmark = pytest.mark.valid_from("Bogota")

MAX_KEY = 2**256 - 1
"""The largest encodable nonce key."""

SLOT_RESULT = 0x01
"""Storage slot the probe contracts write what they read into."""

SLOT_LEGACY_NONCE = 0x02
"""Storage slot recording `TXPARAM` legacy nonce reads."""

SLOT_NONCE_SEQ = 0x03
"""Storage slot recording `TXPARAM` nonce sequence reads."""

SLOT_EXECUTED = 0x04
"""Storage slot a worker writes to record its execution."""

COLD_READS = 40
"""Number of cold balance reads lifting execution above the floor."""

COLD_READ_BASE = 0x10000
"""First of the untouched addresses whose balances are read cold."""

MAX_FLOOR_PADDING = 1 << 16
"""Upper bound of the floor-binding padding search, far above any case."""

BASE_FEE = 7
"""Base fee of the block the fee budget cases land in."""

PRIORITY_FEE = 5
"""Tip per gas the escrow case asks for."""


def floor_binding_padding(floor_binds: Callable[[int], bool]) -> int:
    """
    Return the fewest bytes of frame data for which `floor_binds` holds.

    With that padding the calldata floor binds by the smallest margin the
    data allows, and one byte less leaves the standard cost binding, so a
    client that miscounts the charged data by a single byte charges the
    wrong side.
    """
    low, high = 0, MAX_FLOOR_PADDING
    assert not floor_binds(low) and floor_binds(high)
    while high - low > 1:
        middle = (low + high) // 2
        if floor_binds(middle):
            high = middle
        else:
            low = middle
    return high


def cold_read_burner(pre: Alloc, fork: Fork) -> Tuple[Address, int]:
    """
    Deploy a contract reading `COLD_READS` untouched balances, whose
    execution lifts the standard cost above the calldata floor, and return
    it with the execution gas of a frame running it.
    """
    code = Bytecode()
    for account in range(COLD_READS):
        code += Op.POP(
            Op.BALANCE(address=COLD_READ_BASE + account, address_warm=False)
        )
    code += Op.STOP
    gas = fork.frame_entry_gas_calculator()(target_warm=False) + code.gas_cost(
        fork
    )
    return pre.deploy_contract(code=code), gas


def delegated_sender_code(sender_work: Bytecode) -> Bytecode:
    """
    Return code for an EIP-7702 delegated sender that runs `sender_work`
    in a `SENDER` frame and approves the allowed scope in any other.
    """
    frame_index = Op.TXPARAM(Spec8141.TXPARAM_CURRENT_FRAME_INDEX)
    return Conditional(
        condition=Op.EQ(
            Op.FRAMEPARAM(frame_index, Spec8141.FRAMEPARAM_MODE),
            Spec8141.MODE_SENDER,
        ),
        if_true=sender_work,
        if_false=Op.APPROVE(
            0,
            0,
            Op.FRAMEPARAM(frame_index, Spec8141.FRAMEPARAM_ALLOWED_SCOPE),
        ),
    )


def default_verify_receipt(fork: Fork, state_gas_used: int) -> FrameReceipt:
    """
    Return the receipt of a default-code `VERIFY` frame resolving to the
    sender, charging `state_gas_used` for its nonce transition.
    """
    return FrameReceipt(
        status=Spec8141.STATUS_SUCCESS,
        gas_used=fork.frame_entry_gas_calculator()(target_warm=True),
        state_gas_used=state_gas_used,
    )


def test_keyed_nonce_consumption(
    state_test: StateTestFiller, pre: Alloc, fork: Fork
) -> None:
    """
    Consume a fresh key: its slot becomes one, the approving frame pays
    one slot creation and the account nonce is untouched.
    """
    first_use = keyed_nonce_first_use(fork)
    sender = pre.fund_eoa()
    tx = Transaction(
        sender=sender,
        frames=[Frame.verify()],
        nonce_keys=[NONCE_KEY],
        nonce=0,
    )
    tx.expected_receipt = TransactionReceipt(
        payer=sender,
        cumulative_gas_used=verify_only_tx_gas_used(fork, tx, first_uses=1),
        frame_receipts=[
            FrameReceipt(status=Spec8141.STATUS_SUCCESS),
            default_verify_receipt(fork, first_use),
        ],
    )
    state_test(
        pre=pre,
        tx=tx,
        post={
            Spec.NONCE_MANAGER: Account(
                nonce=Spec.NONCE_MANAGER_NONCE,
                code=Spec.NONCE_MANAGER_CODE,
                storage={keyed_nonce_slot(sender, NONCE_KEY): 1},
            ),
            sender: Account(nonce=0),
        },
    )


@pytest.mark.parametrize(
    "explicit_fields",
    [
        pytest.param(True, id="explicit_empty_key_set"),
        pytest.param(False, id="unset_nonce_fields"),
    ],
)
def test_empty_key_set(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    explicit_fields: bool,
) -> None:
    """
    Select the account nonce with the empty key set, which the framework
    also uses for unset nonce fields: the nonce increments with no state
    gas and the nonce manager's storage stays empty.
    """
    sender = pre.fund_eoa()
    nonce_fields = dict(nonce_keys=[], nonce=0) if explicit_fields else {}
    tx = Transaction(
        sender=sender,
        frames=[Frame.verify()],
        **nonce_fields,
    )
    tx.expected_receipt = TransactionReceipt(
        payer=sender,
        cumulative_gas_used=verify_only_tx_gas_used(fork, tx, first_uses=0),
        frame_receipts=[
            FrameReceipt(status=Spec8141.STATUS_SUCCESS),
            default_verify_receipt(fork, 0),
        ],
    )
    state_test(
        pre=pre,
        tx=tx,
        post={
            Spec.NONCE_MANAGER: Account(
                nonce=Spec.NONCE_MANAGER_NONCE,
                code=Spec.NONCE_MANAGER_CODE,
                storage={},
            ),
            sender: Account(nonce=1),
        },
    )


@pytest.mark.pre_alloc_mutable
@pytest.mark.parametrize(
    "nonce_keys",
    [
        pytest.param([0], id="zero_key"),
        pytest.param([0, NONCE_KEY], id="zero_key_with_another"),
    ],
)
def test_zero_key_is_keyed(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    nonce_keys: List[int],
) -> None:
    """
    Consume a set holding the zero key as keyed nonces: each slot becomes
    one, the approving frame pays one slot creation per key and the
    account nonce, already ahead, is neither checked nor advanced.
    """
    state_gas = keyed_nonce_first_use(fork) * len(nonce_keys)
    sender = pre.fund_eoa(nonce=5)
    tx = Transaction(
        sender=sender,
        frames=[Frame.verify(state_gas_limit=state_gas)],
        nonce_keys=nonce_keys,
        nonce=0,
    )
    tx.expected_receipt = TransactionReceipt(
        payer=sender,
        cumulative_gas_used=verify_only_tx_gas_used(
            fork, tx, first_uses=len(nonce_keys)
        ),
        frame_receipts=[
            FrameReceipt(status=Spec8141.STATUS_SUCCESS),
            default_verify_receipt(fork, state_gas),
        ],
    )
    state_test(
        pre=pre,
        tx=tx,
        post={
            Spec.NONCE_MANAGER: Account(
                storage={
                    keyed_nonce_slot(sender, key): 1 for key in nonce_keys
                },
            ),
            sender: Account(nonce=5),
        },
    )


@pytest.mark.parametrize(
    "nonce_keys",
    [
        pytest.param([NONCE_KEY], id="one_key"),
        pytest.param([0, NONCE_KEY, MAX_KEY], id="three_keys"),
    ],
)
def test_single_use_consumption(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    nonce_keys: List[int],
) -> None:
    """
    Consume fresh keys at `MAX_NONCE_SEQ`: every slot is exhausted at
    that sequence, the approving frame pays one slot creation per key
    and the account nonce is untouched.
    """
    state_gas = keyed_nonce_first_use(fork) * len(nonce_keys)
    sender = pre.fund_eoa()
    tx = Transaction(
        sender=sender,
        frames=[Frame.verify(state_gas_limit=state_gas)],
        nonce_keys=nonce_keys,
        nonce=Spec.MAX_NONCE_SEQ,
    )
    tx.expected_receipt = TransactionReceipt(
        payer=sender,
        cumulative_gas_used=verify_only_tx_gas_used(
            fork, tx, first_uses=len(nonce_keys)
        ),
        frame_receipts=[
            FrameReceipt(status=Spec8141.STATUS_SUCCESS),
            default_verify_receipt(fork, state_gas),
        ],
    )
    state_test(
        pre=pre,
        tx=tx,
        post={
            Spec.NONCE_MANAGER: Account(
                storage={
                    keyed_nonce_slot(sender, key): Spec.MAX_NONCE_SEQ
                    for key in nonce_keys
                },
            ),
            sender: Account(nonce=0),
        },
    )


@pytest.mark.parametrize(
    "nonce_keys",
    [
        pytest.param([1, NONCE_KEY, MAX_KEY], id="three_keys_spanning_range"),
        pytest.param(
            list(range(1, Spec.MAX_NONCE_KEYS + 1)), id="max_key_count"
        ),
    ],
)
def test_multi_key_consumption(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    nonce_keys: List[int],
) -> None:
    """
    Consume a set of fresh keys: every slot becomes one and the
    approving frame pays one slot creation per key.
    """
    state_gas = keyed_nonce_first_use(fork) * len(nonce_keys)
    sender = pre.fund_eoa()
    tx = Transaction(
        sender=sender,
        frames=[Frame.verify(state_gas_limit=state_gas)],
        nonce_keys=nonce_keys,
        nonce=0,
    )
    tx.expected_receipt = TransactionReceipt(
        payer=sender,
        cumulative_gas_used=verify_only_tx_gas_used(
            fork, tx, first_uses=len(nonce_keys)
        ),
        frame_receipts=[
            FrameReceipt(status=Spec8141.STATUS_SUCCESS),
            default_verify_receipt(fork, state_gas),
        ],
    )
    state_test(
        pre=pre,
        tx=tx,
        post={
            Spec.NONCE_MANAGER: Account(
                storage={
                    keyed_nonce_slot(sender, key): 1 for key in nonce_keys
                },
            ),
            sender: Account(nonce=0),
        },
    )


@pytest.mark.pre_alloc_mutable
@pytest.mark.parametrize(
    "current_seq",
    [
        pytest.param(1, id="second_use"),
        pytest.param(127, id="seq_before_rlp_prefix"),
        pytest.param(128, id="seq_with_rlp_prefix"),
        pytest.param(255, id="seq_last_one_byte"),
        pytest.param(256, id="seq_first_two_bytes"),
        pytest.param(Spec.MAX_NONCE_SEQ - 1, id="last_use_before_exhaustion"),
    ],
)
def test_used_key_pays_no_creation(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    current_seq: int,
) -> None:
    """
    Reuse a key at its current sequence: the slot advances by one with
    no state gas, up to the last usable sequence.
    """
    sender = pre.fund_eoa()
    nonce_manager_with_slots(
        pre, used_key_slots(sender, {NONCE_KEY: current_seq})
    )
    tx = Transaction(
        sender=sender,
        frames=[Frame.verify()],
        nonce_keys=[NONCE_KEY],
        nonce=current_seq,
    )
    tx.expected_receipt = TransactionReceipt(
        payer=sender,
        cumulative_gas_used=verify_only_tx_gas_used(fork, tx, first_uses=0),
        frame_receipts=[
            FrameReceipt(status=Spec8141.STATUS_SUCCESS),
            default_verify_receipt(fork, 0),
        ],
    )
    state_test(
        pre=pre,
        tx=tx,
        post={
            Spec.NONCE_MANAGER: Account(
                storage={keyed_nonce_slot(sender, NONCE_KEY): current_seq + 1}
            ),
            sender: Account(nonce=0),
        },
    )


@pytest.mark.pre_alloc_mutable
@pytest.mark.parametrize(
    "nonce_keys",
    [
        pytest.param([NONCE_KEY, OTHER_KEY], id="two_keys"),
        pytest.param(
            list(range(1, Spec.MAX_NONCE_KEYS + 1)), id="max_key_count"
        ),
    ],
)
def test_used_key_set_needs_no_state_gas(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    nonce_keys: List[int],
) -> None:
    """Advance a set of used keys from a frame with no state gas budget."""
    current_seq = 3
    sender = pre.fund_eoa()
    nonce_manager_with_slots(
        pre, used_key_slots(sender, dict.fromkeys(nonce_keys, current_seq))
    )
    tx = Transaction(
        sender=sender,
        frames=[Frame.verify(state_gas_limit=0)],
        nonce_keys=nonce_keys,
        nonce=current_seq,
    )
    tx.expected_receipt = TransactionReceipt(
        payer=sender,
        cumulative_gas_used=verify_only_tx_gas_used(fork, tx, first_uses=0),
        frame_receipts=[
            FrameReceipt(status=Spec8141.STATUS_SUCCESS),
            default_verify_receipt(fork, 0),
        ],
    )
    state_test(
        pre=pre,
        tx=tx,
        post={
            Spec.NONCE_MANAGER: Account(
                storage=used_key_slots(
                    sender, dict.fromkeys(nonce_keys, current_seq + 1)
                )
            ),
            sender: Account(nonce=0),
        },
    )


NONCE_FIELD_ENCODINGS = [
    pytest.param([], 0, id="empty_key_set"),
    pytest.param([NONCE_KEY], 0, id="small_key"),
    pytest.param([NONCE_KEY], Spec.MAX_NONCE_SEQ, id="single_use_key"),
    pytest.param([0], Spec.MAX_NONCE_SEQ, id="single_use_zero_key"),
    pytest.param(
        [NONCE_KEY, OTHER_KEY],
        Spec.MAX_NONCE_SEQ,
        id="single_use_multi_key",
    ),
    pytest.param([MAX_KEY], 0, id="full_width_key"),
    pytest.param([NONCE_KEY], Spec.MAX_NONCE_SEQ - 1, id="wide_seq"),
    pytest.param(
        list(range(MAX_KEY - Spec.MAX_NONCE_KEYS + 1, MAX_KEY + 1)),
        0,
        id="max_full_width_keys",
    ),
    pytest.param([0], 0, id="zero_key"),
]
"""Nonce field encodings, narrowest to widest, then the zero key."""


def sender_at_sequence(
    pre: Alloc, nonce_keys: List[int], nonce_seq: int
) -> EOA:
    """Return a sender whose selected domains all hold `nonce_seq`."""
    if not nonce_seq or (nonce_keys and nonce_seq == Spec.MAX_NONCE_SEQ):
        return pre.fund_eoa()
    if not nonce_keys:
        return pre.fund_eoa(nonce=nonce_seq)
    sender = pre.fund_eoa()
    nonce_manager_with_slots(
        pre, used_key_slots(sender, dict.fromkeys(nonce_keys, nonce_seq))
    )
    return sender


def first_use_count(nonce_keys: List[int], nonce_seq: int) -> int:
    """Return the slots a set creates, all of them fresh at sequence zero."""
    if nonce_seq and nonce_seq != Spec.MAX_NONCE_SEQ:
        return 0
    return len(nonce_keys)


@pytest.mark.pre_alloc_mutable
@pytest.mark.parametrize("nonce_keys,nonce_seq", NONCE_FIELD_ENCODINGS)
def test_nonce_fields_priced_as_calldata(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    nonce_keys: List[int],
    nonce_seq: int,
) -> None:
    """
    Price the nonce field encoding in the standard intrinsic cost of a
    transaction whose execution exceeds the calldata floor.
    """
    sender = sender_at_sequence(pre, nonce_keys, nonce_seq)
    first_uses = first_use_count(nonce_keys, nonce_seq)
    state_gas = first_uses * keyed_nonce_first_use(fork)
    burner_code = Bytecode()
    for account in range(COLD_READS):
        burner_code += Op.POP(
            Op.BALANCE(address=COLD_READ_BASE + account, address_warm=False)
        )
    burner_code += Op.STOP
    burner = pre.deploy_contract(code=burner_code)
    burner_gas = fork.frame_entry_gas_calculator()(
        target_warm=False
    ) + burner_code.gas_cost(fork)
    tx = Transaction(
        sender=sender,
        frames=[
            Frame.verify(state_gas_limit=state_gas),
            Frame.default(
                target=burner, gas_limit=burner_gas, state_gas_limit=0
            ),
        ],
        nonce_keys=nonce_keys,
        nonce=nonce_seq,
    )
    tx.sign()
    assert tx.frames is not None
    intrinsic_calculator = fork.frame_transaction_intrinsic_cost_calculator()
    intrinsic = intrinsic_calculator(
        frames=tx.frames,
        nonce_keys=nonce_keys,
        nonce_seq=nonce_seq,
        return_cost_deducted_prior_execution=True,
    )
    execution_used = (
        intrinsic
        + int(tx.frames[0].gas_limit)
        + fork.frame_entry_gas_calculator()(target_warm=True)
        + burner_gas
    )
    floor = fork.frame_transaction_data_floor_cost_calculator()(
        frames=tx.frames,
        nonce_keys=nonce_keys,
        nonce_seq=nonce_seq,
    )
    if nonce_keys and nonce_seq == Spec.MAX_NONCE_SEQ:
        sequential_intrinsic = intrinsic_calculator(
            frames=tx.frames,
            nonce_keys=nonce_keys,
            nonce_seq=1,
            return_cost_deducted_prior_execution=True,
        )
        sequential_floor = fork.frame_transaction_data_floor_cost_calculator()(
            frames=tx.frames,
            nonce_keys=nonce_keys,
            nonce_seq=1,
        )
        sequence_one_cost = fork.calldata_gas_calculator()(data=b"\x01")
        gas_costs = fork.gas_costs()
        floor_cost_per_byte = (
            gas_costs.TX_DATA_TOKEN_STANDARD * gas_costs.TX_DATA_TOKEN_FLOOR
        )
        assert intrinsic + sequence_one_cost == sequential_intrinsic
        assert floor + floor_cost_per_byte == sequential_floor
    assert floor < execution_used
    tx.expected_receipt = TransactionReceipt(
        payer=sender, cumulative_gas_used=execution_used + state_gas
    )
    state_test(pre=pre, tx=tx, post={})


@pytest.mark.parametrize("nonce_keys,nonce_seq", NONCE_FIELD_ENCODINGS[:3])
def test_nonce_fields_in_calldata_floor(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    nonce_keys: List[int],
    nonce_seq: int,
) -> None:
    """
    Count the nonce field encoding in the calldata floor of a
    transaction whose frame data lifts the floor above its standard cost,
    by the smallest margin the data allows.
    """
    sender = sender_at_sequence(pre, nonce_keys, nonce_seq)
    first_uses = first_use_count(nonce_keys, nonce_seq)
    state_gas = first_uses * keyed_nonce_first_use(fork)
    worker, worker_gas = cold_read_burner(pre, fork)
    verify_gas = fork.frame_entry_gas_calculator()(target_warm=True)

    def build(padding: int) -> Tuple[Transaction, int, int]:
        """Return the signed transaction, its standard cost and its floor."""
        tx = Transaction(
            sender=sender,
            frames=[
                Frame.verify(gas_limit=verify_gas, state_gas_limit=state_gas),
                Frame.default(
                    target=worker,
                    gas_limit=worker_gas,
                    state_gas_limit=0,
                    data=bytes(padding),
                ),
            ],
            nonce_keys=nonce_keys,
            nonce=nonce_seq,
        )
        tx.sign()
        assert tx.frames is not None
        floor = fork.frame_transaction_data_floor_cost_calculator()(
            frames=tx.frames,
            nonce_keys=nonce_keys,
            nonce_seq=nonce_seq,
        )
        standard_gas_limit = (
            fork.frame_transaction_intrinsic_cost_calculator()(
                frames=tx.frames,
                nonce_keys=nonce_keys,
                nonce_seq=nonce_seq,
                return_cost_deducted_prior_execution=True,
            )
            + sum(frame.gas_limit for frame in tx.frames)
        )
        return tx, standard_gas_limit, floor

    def floor_binds(padding: int) -> bool:
        _, standard_gas_limit, floor = build(padding)
        return floor > standard_gas_limit

    tx, standard_gas_limit, floor = build(floor_binding_padding(floor_binds))
    assert floor > standard_gas_limit
    tx.expected_receipt = TransactionReceipt(
        payer=sender, cumulative_gas_used=floor + state_gas
    )
    state_test(pre=pre, tx=tx, post={})


@pytest.mark.pre_alloc_mutable
@pytest.mark.parametrize(
    "nonce_keys,nonce_seq",
    [
        pytest.param([], 0, id="empty_key_set"),
        pytest.param([0], 0, id="zero_key"),
        pytest.param([NONCE_KEY], 0, id="fresh_key"),
        pytest.param([NONCE_KEY], 1, id="used_key"),
        pytest.param([NONCE_KEY, OTHER_KEY], 0, id="two_keys"),
        pytest.param(
            list(range(1, Spec.MAX_NONCE_KEYS + 1)), 0, id="max_keys"
        ),
    ],
)
@pytest.mark.parametrize("regime", ["standard", "floor", "below_floor"])
def test_keyed_nonce_access_cost(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    nonce_keys: List[int],
    nonce_seq: int,
    regime: str,
) -> None:
    """
    Charge `KEYED_NONCE_ACCESS_COST` for every nonce key, zero included,
    in both the intrinsic cost and the calldata floor, whichever binds.
    The empty key set pays nothing, and a used key pays the same as a
    fresh one.

    A worker's cold reads keep the standard cost above the calldata floor
    in `standard`. In `floor` the worker's frame data lifts the floor above
    the standard cost by the smallest margin the data allows, and
    `below_floor` carries one byte less, so the standard cost binds again.
    """
    sender = sender_at_sequence(pre, nonce_keys, nonce_seq)
    state_gas = first_use_count(nonce_keys, nonce_seq) * keyed_nonce_first_use(
        fork
    )
    worker, worker_gas = cold_read_burner(pre, fork)
    verify_gas = fork.frame_entry_gas_calculator()(target_warm=True)

    access = keyed_nonce_access_cost(fork, nonce_keys)
    own_nonce_data = nonce_field_calldata(nonce_keys, nonce_seq)
    legacy_nonce_data = nonce_field_calldata([], 0)
    gas_costs = fork.gas_costs()
    calldata_gas = fork.calldata_gas_calculator()
    floor_gas_per_byte = (
        gas_costs.TX_DATA_TOKEN_STANDARD * gas_costs.TX_DATA_TOKEN_FLOOR
    )
    intrinsic_calculator = fork.frame_transaction_intrinsic_cost_calculator()
    floor_calculator = fork.frame_transaction_data_floor_cost_calculator()

    def build(padding: int) -> Tuple[Transaction, int, int]:
        """Return the signed transaction, its execution gas and its floor."""
        tx = Transaction(
            sender=sender,
            frames=[
                Frame.verify(gas_limit=verify_gas, state_gas_limit=state_gas),
                Frame.default(
                    target=worker,
                    gas_limit=worker_gas,
                    state_gas_limit=0,
                    data=bytes(padding),
                ),
            ],
            nonce_keys=nonce_keys,
            nonce=nonce_seq,
        )
        tx.sign()
        assert tx.frames is not None
        # Price the transaction with the empty key set, which carries no
        # access cost, then swap in its own nonce fields and add the cost.
        intrinsic = (
            intrinsic_calculator(
                frames=tx.frames,
                nonce_keys=[],
                nonce_seq=0,
                return_cost_deducted_prior_execution=True,
            )
            - calldata_gas(data=legacy_nonce_data)
            + calldata_gas(data=own_nonce_data)
            + access
        )
        floor = (
            floor_calculator(
                frames=tx.frames,
                nonce_keys=[],
                nonce_seq=0,
            )
            + (len(own_nonce_data) - len(legacy_nonce_data))
            * floor_gas_per_byte
            + access
        )
        return (
            tx,
            intrinsic + int(tx.frames[0].gas_limit) + verify_gas + worker_gas,
            floor,
        )

    def floor_binds(padding: int) -> bool:
        _, execution_used, floor = build(padding)
        return floor > execution_used

    padding = 0
    if regime != "standard":
        padding = floor_binding_padding(floor_binds)
        if regime == "below_floor":
            padding -= 1
    tx, execution_used, floor = build(padding)
    assert (floor > execution_used) == (regime == "floor")
    tx.expected_receipt = TransactionReceipt(
        payer=sender,
        cumulative_gas_used=max(execution_used, floor) + state_gas,
    )
    state_test(pre=pre, tx=tx, post={})


@pytest.mark.pre_alloc_mutable
@pytest.mark.parametrize(
    "nonce_keys,nonce_seq,sender_nonce,used_keys,error",
    [
        pytest.param(
            [NONCE_KEY],
            1,
            0,
            {},
            TransactionException.NONCE_MISMATCH_TOO_HIGH,
            id="fresh_key_nonzero_seq",
            marks=pytest.mark.exception_test,
        ),
        pytest.param(
            [],
            1,
            0,
            {},
            TransactionException.NONCE_MISMATCH_TOO_HIGH,
            id="empty_key_set_seq_too_high",
            marks=pytest.mark.exception_test,
        ),
        pytest.param(
            [],
            0,
            1,
            {},
            TransactionException.NONCE_MISMATCH_TOO_LOW,
            id="empty_key_set_seq_too_low",
            marks=pytest.mark.exception_test,
        ),
        pytest.param(
            [0],
            1,
            1,
            {},
            TransactionException.NONCE_MISMATCH_TOO_HIGH,
            id="zero_key_ignores_account_nonce",
            marks=pytest.mark.exception_test,
        ),
        pytest.param(
            [NONCE_KEY],
            2,
            0,
            {NONCE_KEY: 3},
            TransactionException.NONCE_MISMATCH_TOO_LOW,
            id="used_key_seq_too_low",
            marks=pytest.mark.exception_test,
        ),
        pytest.param(
            [NONCE_KEY],
            4,
            0,
            {NONCE_KEY: 3},
            TransactionException.NONCE_MISMATCH_TOO_HIGH,
            id="used_key_seq_too_high",
            marks=pytest.mark.exception_test,
        ),
        pytest.param(
            [NONCE_KEY],
            Spec.MAX_NONCE_SEQ - 1,
            0,
            {NONCE_KEY: Spec.MAX_NONCE_SEQ},
            TransactionException.NONCE_MISMATCH_TOO_LOW,
            id="exhausted_key",
            marks=pytest.mark.exception_test,
        ),
        pytest.param(
            [NONCE_KEY, OTHER_KEY],
            0,
            0,
            {NONCE_KEY: 1},
            TransactionException.NONCE_MISMATCH_TOO_LOW,
            id="mixed_set_seq_of_fresh_key",
            marks=pytest.mark.exception_test,
        ),
        pytest.param(
            [NONCE_KEY, OTHER_KEY],
            1,
            0,
            {NONCE_KEY: 1},
            TransactionException.NONCE_MISMATCH_TOO_HIGH,
            id="mixed_set_seq_of_used_key",
            marks=pytest.mark.exception_test,
        ),
        pytest.param(
            [NONCE_KEY, OTHER_KEY],
            3,
            0,
            {NONCE_KEY: 3, OTHER_KEY: 4},
            TransactionException.NONCE_MISMATCH_TOO_LOW,
            id="mixed_set_used_key_ahead",
            marks=pytest.mark.exception_test,
        ),
        pytest.param(
            [NONCE_KEY],
            Spec.MAX_NONCE_SEQ,
            0,
            {NONCE_KEY: Spec.MAX_NONCE_SEQ},
            TransactionException.NONCE_MISMATCH_TOO_LOW,
            id="single_use_on_exhausted_key",
            marks=pytest.mark.exception_test,
        ),
        pytest.param(
            [NONCE_KEY],
            Spec.MAX_NONCE_SEQ,
            0,
            {NONCE_KEY: 1},
            TransactionException.NONCE_MISMATCH_TOO_LOW,
            id="single_use_on_used_key",
            marks=pytest.mark.exception_test,
        ),
        pytest.param(
            [NONCE_KEY, OTHER_KEY],
            Spec.MAX_NONCE_SEQ,
            0,
            {OTHER_KEY: 1},
            TransactionException.NONCE_MISMATCH_TOO_LOW,
            id="single_use_with_one_used_key",
            marks=pytest.mark.exception_test,
        ),
        pytest.param(
            [NONCE_KEY],
            0,
            5,
            {},
            None,
            id="keyed_domain_ignores_account_nonce",
        ),
    ],
)
def test_stateful_validity(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    nonce_keys: List[int],
    nonce_seq: int,
    sender_nonce: int,
    used_keys: Dict[int, int],
    error: Optional[TransactionException],
) -> None:
    """
    Reject a sequence that differs from any selected domain's current
    one, or a single-use set holding a used key, and ignore the account
    nonce for a keyed domain.
    """
    sender = pre.fund_eoa(nonce=sender_nonce)
    if used_keys:
        nonce_manager_with_slots(pre, used_key_slots(sender, used_keys))
    tx = Transaction(
        sender=sender,
        frames=[Frame.verify()],
        nonce_keys=nonce_keys,
        nonce=nonce_seq,
        error=error,
    )
    post = {}
    if error is None:
        post[Spec.NONCE_MANAGER] = Account(
            storage={keyed_nonce_slot(sender, NONCE_KEY): 1}
        )
        post[sender] = Account(nonce=sender_nonce)
    state_test(pre=pre, tx=tx, post=post)


KEY_SET_CASES = [
    pytest.param(
        list(range(1, Spec.MAX_NONCE_KEYS + 2)),
        0,
        TransactionException.TYPE_6_INVALID_FRAME_FORMAT,
        id="key_count_above_max",
        marks=pytest.mark.exception_test,
    ),
    pytest.param(
        [2, 1],
        0,
        TransactionException.TYPE_6_INVALID_FRAME_FORMAT,
        id="decreasing_keys",
        marks=pytest.mark.exception_test,
    ),
    pytest.param(
        [1, 1],
        0,
        TransactionException.TYPE_6_INVALID_FRAME_FORMAT,
        id="duplicate_keys",
        marks=pytest.mark.exception_test,
    ),
    pytest.param(
        [0, 0],
        0,
        TransactionException.TYPE_6_INVALID_FRAME_FORMAT,
        id="zero_key_repeated",
        marks=pytest.mark.exception_test,
    ),
    pytest.param(
        [2**256],
        0,
        TransactionException.TYPE_6_INVALID_FRAME_FORMAT,
        id="key_beyond_width",
        marks=pytest.mark.exception_test,
    ),
    pytest.param(
        [],
        Spec.MAX_NONCE_SEQ,
        TransactionException.NONCE_IS_MAX,
        id="empty_key_set_seq_at_max",
        marks=pytest.mark.exception_test,
    ),
    pytest.param(
        [NONCE_KEY],
        Spec.MAX_NONCE_SEQ + 1,
        TransactionException.TYPE_6_INVALID_FRAME_FORMAT,
        id="seq_beyond_width",
        marks=pytest.mark.exception_test,
    ),
]
"""
Key sets and sequences rejected regardless of state: malformed sets,
values beyond their field widths, and the empty key set at the
exhausted sequence.
"""


@pytest.mark.parametrize("nonce_keys,nonce_seq,error", KEY_SET_CASES)
def test_static_validity(
    state_test: StateTestFiller,
    pre: Alloc,
    nonce_keys: List[int],
    nonce_seq: int,
    error: TransactionException,
) -> None:
    """Reject a malformed key set or sequence and consume nothing."""
    sender = pre.fund_eoa()
    tx = Transaction(
        sender=sender,
        frames=[Frame.verify()],
        nonce_keys=nonce_keys,
        nonce=nonce_seq,
        error=error,
    )
    state_test(
        pre=pre,
        tx=tx,
        post={
            Spec.NONCE_MANAGER: Account(storage={}),
            sender: Account(nonce=0),
        },
    )


@pytest.mark.parametrize("nonce_keys,nonce_seq,error", KEY_SET_CASES)
def test_static_validity_transaction(
    transaction_test: TransactionTestFiller,
    pre: Alloc,
    nonce_keys: List[int],
    nonce_seq: int,
    error: TransactionException,
) -> None:
    """Reject the `test_static_validity` cases as transaction tests."""
    sender = pre.fund_eoa()
    tx = Transaction(
        sender=sender,
        frames=[Frame.verify()],
        nonce_keys=nonce_keys,
        nonce=nonce_seq,
        error=error,
    )
    transaction_test(pre=pre, tx=tx)


GAS_CAP_CASES = [
    pytest.param(0, None, id="at_cap"),
    pytest.param(
        1,
        TransactionException.GAS_LIMIT_EXCEEDS_MAXIMUM,
        id="above_cap",
        marks=pytest.mark.exception_test,
    ),
]
"""
Gas in excess of the per-transaction cap, with the exception the excess
must be rejected with.
"""


def max_key_set_at_gas_cap(
    pre: Alloc,
    fork: Fork,
    floor_bound: bool,
    cap_excess: int,
    error: Optional[TransactionException],
) -> Transaction:
    """
    Return a transaction using the maximum key set whose standard cost,
    or calldata floor if `floor_bound`, lands `cap_excess` above the
    per-transaction gas cap.
    """
    sender = pre.deploy_contract(
        code=Op.APPROVE(0, 0, Spec8141.APPROVE_EXECUTION_AND_PAYMENT),
        balance=10**18,
    )
    nonce_keys = list(range(1, Spec.MAX_NONCE_KEYS + 1))
    state_gas_limit = len(nonce_keys) * keyed_nonce_first_use(fork)
    cap = fork.transaction_gas_limit_cap()
    assert cap is not None
    if floor_bound:
        # The floor grows by whole bytes of data, so the boundary pair is
        # the longest data whose floor fits under the cap and one byte
        # more.
        gas_costs = fork.gas_costs()
        floor_per_byte = (
            gas_costs.TX_DATA_TOKEN_STANDARD * gas_costs.TX_DATA_TOKEN_FLOOR
        )
        base = fork.frame_transaction_data_floor_cost_calculator()(
            frames=2, nonce_keys=nonce_keys
        )
        data_length = (cap - base) // floor_per_byte + cap_excess
        frames = [
            Frame.verify(state_gas_limit=state_gas_limit),
            Frame.default(gas_limit=0, data=Bytes(bytes(data_length))),
        ]
    else:
        # A contract sender has no key (so no proof frame is added) and
        # the frame carries no data, so the calculator prices the
        # intrinsic cost exactly.
        intrinsic = fork.frame_transaction_intrinsic_cost_calculator()(
            frames=1,
            nonce_keys=nonce_keys,
            return_cost_deducted_prior_execution=True,
        )
        frames = [
            Frame.verify(
                gas_limit=cap - intrinsic + cap_excess,
                state_gas_limit=state_gas_limit,
            )
        ]
    return Transaction(
        sender=sender,
        frames=frames,
        nonce_keys=nonce_keys,
        nonce=0,
        error=error,
    )


@pytest.mark.parametrize(
    "floor_bound", [False, True], ids=["standard", "floor"]
)
@pytest.mark.parametrize("cap_excess,error", GAS_CAP_CASES)
def test_gas_limit_cap_counts_keyed_nonce_access(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    floor_bound: bool,
    cap_excess: int,
    error: Optional[TransactionException],
) -> None:
    """
    Count `KEYED_NONCE_ACCESS_COST` toward the per-transaction gas cap
    through both the standard cost and the calldata floor, with the
    maximum key set landing on the cap or one above.
    """
    tx = max_key_set_at_gas_cap(pre, fork, floor_bound, cap_excess, error)
    assert tx.sender is not None and tx.nonce_keys is not None
    written = {keyed_nonce_slot(tx.sender, key): 1 for key in tx.nonce_keys}
    state_test(
        pre=pre,
        tx=tx,
        post={Spec.NONCE_MANAGER: Account(storage={} if error else written)},
    )


@pytest.mark.parametrize(
    "floor_bound", [False, True], ids=["standard", "floor"]
)
@pytest.mark.parametrize("cap_excess,error", GAS_CAP_CASES)
def test_gas_limit_cap_counts_keyed_nonce_access_transaction(
    transaction_test: TransactionTestFiller,
    pre: Alloc,
    fork: Fork,
    floor_bound: bool,
    cap_excess: int,
    error: Optional[TransactionException],
) -> None:
    """
    Check the `test_gas_limit_cap_counts_keyed_nonce_access` cases as
    transaction tests.
    """
    tx = max_key_set_at_gas_cap(pre, fork, floor_bound, cap_excess, error)
    transaction_test(pre=pre, tx=tx)


@pytest.mark.parametrize(
    "shortfall,error",
    [
        pytest.param(0, None, id="exact_max_cost"),
        pytest.param(
            1,
            TransactionException.TYPE_6_INVALID_FRAME_EXECUTION,
            id="one_wei_short",
            marks=pytest.mark.exception_test,
        ),
    ],
)
def test_payer_max_cost_counts_keyed_nonce_access(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    shortfall: int,
    error: Optional[TransactionException],
) -> None:
    """
    Count `KEYED_NONCE_ACCESS_COST` in the maximum cost the payer must
    hold at payment approval, funding the maximum key set's payer with
    exactly that cost or one wei less.
    """
    nonce_keys = list(range(1, Spec.MAX_NONCE_KEYS + 1))
    frame = Frame.verify(
        state_gas_limit=len(nonce_keys) * keyed_nonce_first_use(fork)
    )
    max_gas = fork.frame_transaction_intrinsic_cost_calculator()(
        frames=[frame], nonce_keys=nonce_keys
    )
    # A budget of exactly the worst case leaves no tip, so the payer
    # escrows the maximum gas at the base fee.
    max_cost = max_gas * BASE_FEE
    sender = pre.deploy_contract(
        code=Op.APPROVE(0, 0, Spec8141.APPROVE_EXECUTION_AND_PAYMENT),
        balance=max_cost - shortfall,
    )
    written = {keyed_nonce_slot(sender, key): 1 for key in nonce_keys}
    state_test(
        env=Environment(base_fee_per_gas=BASE_FEE),
        pre=pre,
        tx=Transaction(
            sender=sender,
            frames=[frame],
            nonce_keys=nonce_keys,
            nonce=0,
            max_fee=max_cost,
            error=error,
        ),
        post={Spec.NONCE_MANAGER: Account(storage={} if error else written)},
    )


@pytest.mark.parametrize(
    "budget_shortfall",
    [
        pytest.param(0, id="exact"),
        pytest.param(1, id="one_wei_short", marks=pytest.mark.exception_test),
    ],
)
def test_max_fee_counts_keyed_nonce_access(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    budget_shortfall: int,
) -> None:
    """
    Require a `max_fee` covering the maximum key set's worst case, its
    `KEYED_NONCE_ACCESS_COST` included in the maximum gas, and reject a
    budget one wei short of it before any frame executes.
    """
    nonce_keys = list(range(1, Spec.MAX_NONCE_KEYS + 1))
    frame = Frame.verify(
        state_gas_limit=len(nonce_keys) * keyed_nonce_first_use(fork)
    )
    max_gas = fork.frame_transaction_intrinsic_cost_calculator()(
        frames=[frame], nonce_keys=nonce_keys
    )
    sender = pre.deploy_contract(
        code=Op.APPROVE(0, 0, Spec8141.APPROVE_EXECUTION_AND_PAYMENT),
        balance=10**18,
    )
    written = {keyed_nonce_slot(sender, key): 1 for key in nonce_keys}
    state_test(
        env=Environment(base_fee_per_gas=BASE_FEE),
        pre=pre,
        tx=Transaction(
            sender=sender,
            frames=[frame],
            nonce_keys=nonce_keys,
            nonce=0,
            max_fee=max_gas * BASE_FEE - budget_shortfall,
            error=(
                TransactionException.INSUFFICIENT_MAX_FEE_PER_GAS
                if budget_shortfall
                else None
            ),
        ),
        post={
            Spec.NONCE_MANAGER: Account(
                storage={} if budget_shortfall else written
            )
        },
    )


def test_escrow_counts_keyed_nonce_access(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
) -> None:
    """
    Escrow the maximum key set's worst case plus the full tip at payment
    approval, its `KEYED_NONCE_ACCESS_COST` included in the maximum gas,
    as a later frame reads off the sender's balance.
    """
    nonce_keys = list(range(1, Spec.MAX_NONCE_KEYS + 1))
    funds = 10**18
    # A contract sender has no key (so no proof frame is added), so the
    # calculator prices the maximum gas exactly.
    sender = pre.deploy_contract(
        code=Op.APPROVE(0, 0, Spec8141.APPROVE_EXECUTION_AND_PAYMENT),
        balance=funds,
    )
    probe_store = Op.SSTORE(
        SLOT_RESULT,
        Op.SUB(funds, Op.BALANCE(Op.TXPARAM(Spec8141.TXPARAM_SENDER))),
    )
    probe_frame = Frame.default(
        target=pre.deploy_contract(code=probe_store),
        state_gas_limit=probe_store.state_cost(fork),
    )
    tx = Transaction(
        sender=sender,
        frames=[
            Frame.verify(
                state_gas_limit=len(nonce_keys) * keyed_nonce_first_use(fork)
            ),
            probe_frame,
        ],
        nonce_keys=nonce_keys,
        nonce=0,
        max_priority_fee_per_gas=PRIORITY_FEE,
    )
    assert tx.frames is not None
    max_gas = fork.frame_transaction_intrinsic_cost_calculator()(
        frames=tx.frames, nonce_keys=nonce_keys, nonce_seq=tx.nonce
    )
    state_test(
        env=Environment(base_fee_per_gas=BASE_FEE),
        pre=pre,
        tx=tx,
        post={
            probe_frame.target: Account(
                storage={SLOT_RESULT: max_gas * (BASE_FEE + PRIORITY_FEE)}
            )
        },
    )


@pytest.mark.pre_alloc_mutable
@pytest.mark.parametrize(
    "nonce_keys,nonce_seq",
    [
        pytest.param([5, 9], 0, id="keyed_set"),
        pytest.param([5, 9], 4, id="used_keyed_set"),
        pytest.param([5, 9], Spec.MAX_NONCE_SEQ, id="single_use_keyed_set"),
        pytest.param([0], 2, id="zero_key"),
        pytest.param([], 3, id="empty_key_set"),
    ],
)
def test_txparam_nonce_fields(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    nonce_keys: List[int],
    nonce_seq: int,
) -> None:
    """
    Read the sequence, the pre-state legacy nonce, the key count, the
    key set hash and the first key through `TXPARAM`.
    """
    sender_nonce = 3
    storage = Storage()
    probe_code = (
        Op.SSTORE(
            storage.store_next(nonce_seq), Op.TXPARAM(Spec.TXPARAM_NONCE_SEQ)
        )
        + Op.SSTORE(
            storage.store_next(sender_nonce),
            Op.TXPARAM(Spec.TXPARAM_LEGACY_NONCE),
        )
        + Op.SSTORE(
            storage.store_next(len(nonce_keys)),
            Op.TXPARAM(Spec.TXPARAM_NONCE_KEY_COUNT),
        )
        + Op.SSTORE(
            storage.store_next(nonce_keys_hash(nonce_keys)),
            Op.TXPARAM(Spec.TXPARAM_NONCE_KEYS_HASH),
        )
        + Op.SSTORE(
            storage.store_next(nonce_keys[0] if nonce_keys else 0),
            Op.TXPARAM(Spec.TXPARAM_NONCE_KEY_0),
        )
        + Op.STOP
    )
    probe = pre.deploy_contract(code=probe_code)
    sender = pre.fund_eoa(nonce=sender_nonce)
    if nonce_keys and 0 < nonce_seq < Spec.MAX_NONCE_SEQ:
        nonce_manager_with_slots(
            pre, used_key_slots(sender, dict.fromkeys(nonce_keys, nonce_seq))
        )
    tx = Transaction(
        sender=sender,
        frames=[
            Frame.verify(),
            Frame.default(
                target=probe,
                state_gas_limit=probe_code.state_cost(fork),
            ),
        ],
        nonce_keys=nonce_keys,
        nonce=nonce_seq,
    )
    state_test(
        pre=pre,
        tx=tx,
        post={
            probe: Account(storage=storage),
            sender: Account(
                nonce=sender_nonce if nonce_keys else sender_nonce + 1
            ),
        },
    )


@pytest.mark.parametrize(
    "selector",
    [
        pytest.param(Spec.TXPARAM_FIRST_UNDEFINED, id="first_undefined"),
        pytest.param(
            0x100 | Spec.TXPARAM_LEGACY_NONCE, id="byte_aliased_legacy_nonce"
        ),
        pytest.param(
            (1 << 255) | Spec.TXPARAM_LEGACY_NONCE,
            id="high_bit_aliased_legacy_nonce",
        ),
    ],
)
def test_txparam_undefined_selector_halts(
    state_test: StateTestFiller, pre: Alloc, selector: int
) -> None:
    """
    Halt on the first `TXPARAM` selector past this EIP's and on wider
    values whose low byte aliases a defined EIP-8250 selector,
    discarding a marker written before the read.
    """
    sender = pre.fund_eoa()
    probe = pre.deploy_contract(
        code=Op.SSTORE(SLOT_RESULT, 0xFF)
        + Op.POP(Op.TXPARAM(selector))
        + Op.STOP
    )
    probe_frame = Frame.default(target=probe)
    tx = Transaction(
        sender=sender,
        frames=[Frame.verify(), probe_frame],
        nonce_keys=[NONCE_KEY],
        nonce=0,
        expected_receipt=TransactionReceipt(
            payer=sender,
            frame_receipts=[
                FrameReceipt(status=Spec8141.STATUS_SUCCESS),
                FrameReceipt(status=Spec8141.STATUS_SUCCESS),
                FrameReceipt(
                    status=Spec8141.STATUS_FAILURE,
                    gas_used=probe_frame.gas_limit,
                ),
            ],
        ),
    )
    state_test(
        pre=pre,
        tx=tx,
        post={probe: Account(storage={SLOT_RESULT: 0})},
    )


@pytest.mark.pre_alloc_mutable
def test_legacy_nonce_txparam_stable_across_create(
    state_test: StateTestFiller, pre: Alloc, fork: Fork
) -> None:
    """
    Keep the legacy nonce `TXPARAM` at its pre-state value and the
    sequence at the keyed one after a `CREATE` bumps the account nonce.
    """
    sender_nonce = 3
    creator = pre.deploy_contract(
        code=delegated_sender_code(
            Op.POP(Op.CREATE(0, 0, 0))
            + Op.SSTORE(
                SLOT_LEGACY_NONCE, Op.TXPARAM(Spec.TXPARAM_LEGACY_NONCE)
            )
            + Op.SSTORE(SLOT_NONCE_SEQ, Op.TXPARAM(Spec.TXPARAM_NONCE_SEQ))
            + Op.STOP
        )
    )
    sender = pre.fund_eoa(nonce=sender_nonce, delegation=creator)
    tx = Transaction(
        sender=sender,
        frames=[Frame.verify(), Frame.sender()],
        nonce_keys=[NONCE_KEY],
        nonce=0,
        expected_receipt=TransactionReceipt(
            payer=sender,
            frame_receipts=[
                FrameReceipt(status=Spec8141.STATUS_SUCCESS),
                FrameReceipt(
                    status=Spec8141.STATUS_SUCCESS,
                    state_gas_used=keyed_nonce_first_use(fork),
                ),
                FrameReceipt(status=Spec8141.STATUS_SUCCESS),
            ],
        ),
    )
    created = compute_create_address(address=sender, nonce=sender_nonce)
    state_test(
        pre=pre,
        tx=tx,
        post={
            sender: Account(
                nonce=sender_nonce + 1,
                storage={
                    SLOT_LEGACY_NONCE: sender_nonce,
                    SLOT_NONCE_SEQ: 0,
                },
            ),
            created: Account(nonce=1, code=b""),
            Spec.NONCE_MANAGER: Account(
                storage={keyed_nonce_slot(sender, NONCE_KEY): 1}
            ),
        },
    )


def test_consumption_survives_frame_revert(
    state_test: StateTestFiller, pre: Alloc, fork: Fork
) -> None:
    """Keep a consumed key and its state gas when a later frame reverts."""
    first_use = keyed_nonce_first_use(fork)
    reverter = pre.deploy_contract(code=Op.REVERT(0, 0))
    sender = pre.fund_eoa()
    tx = Transaction(
        sender=sender,
        frames=[Frame.verify(), Frame.sender(target=reverter)],
        nonce_keys=[NONCE_KEY],
        nonce=0,
        expected_receipt=TransactionReceipt(
            payer=sender,
            frame_receipts=[
                FrameReceipt(status=Spec8141.STATUS_SUCCESS),
                default_verify_receipt(fork, first_use),
                FrameReceipt(status=Spec8141.STATUS_FAILURE),
            ],
        ),
    )
    state_test(
        pre=pre,
        tx=tx,
        post={
            Spec.NONCE_MANAGER: Account(
                storage={keyed_nonce_slot(sender, NONCE_KEY): 1}
            ),
            sender: Account(nonce=0),
        },
    )


def test_consumption_survives_atomic_batch_unroll(
    state_test: StateTestFiller, pre: Alloc, fork: Fork
) -> None:
    """
    Keep a consumed key, the payer and the state gas when an atomic
    batch after the approval unrolls.
    """
    first_use = keyed_nonce_first_use(fork)
    writer = pre.deploy_contract(code=Op.SSTORE(SLOT_EXECUTED, 1) + Op.STOP)
    reverter = pre.deploy_contract(code=Op.REVERT(0, 0))
    sender = pre.fund_eoa()
    tx = Transaction(
        sender=sender,
        frames=[
            Frame.verify(),
            Frame.sender(target=writer, flags=Spec8141.ATOMIC_BATCH_FLAG),
            Frame.sender(target=reverter),
        ],
        nonce_keys=[NONCE_KEY],
        nonce=0,
        expected_receipt=TransactionReceipt(
            payer=sender,
            frame_receipts=[
                FrameReceipt(status=Spec8141.STATUS_SUCCESS),
                default_verify_receipt(fork, first_use),
                FrameReceipt(status=Spec8141.STATUS_SUCCESS, state_gas_used=0),
                FrameReceipt(status=Spec8141.STATUS_FAILURE),
            ],
        ),
    )
    state_test(
        pre=pre,
        tx=tx,
        post={
            Spec.NONCE_MANAGER: Account(
                storage={keyed_nonce_slot(sender, NONCE_KEY): 1}
            ),
            writer: Account(storage={SLOT_EXECUTED: 0}),
            sender: Account(nonce=0),
        },
    )


@pytest.mark.parametrize(
    "key_count",
    [pytest.param(1, id="one_key"), pytest.param(2, id="two_keys")],
)
def test_first_use_state_gas_exact_budget(
    state_test: StateTestFiller, pre: Alloc, fork: Fork, key_count: int
) -> None:
    """Approve with a state budget of exactly the first-use charge."""
    state_gas = keyed_nonce_first_use(fork) * key_count
    nonce_keys = [NONCE_KEY + index for index in range(key_count)]
    sender = pre.fund_eoa()
    tx = Transaction(
        sender=sender,
        frames=[Frame.verify(state_gas_limit=state_gas)],
        nonce_keys=nonce_keys,
        nonce=0,
        expected_receipt=TransactionReceipt(
            payer=sender,
            frame_receipts=[
                FrameReceipt(status=Spec8141.STATUS_SUCCESS),
                default_verify_receipt(fork, state_gas),
            ],
        ),
    )
    state_test(
        pre=pre,
        tx=tx,
        post={
            Spec.NONCE_MANAGER: Account(
                storage={
                    keyed_nonce_slot(sender, key): 1 for key in nonce_keys
                }
            ),
        },
    )


@pytest.mark.exception_test
@pytest.mark.parametrize(
    "key_count",
    [pytest.param(1, id="one_key"), pytest.param(2, id="two_keys")],
)
def test_first_use_state_gas_short_budget_fails_verify(
    state_test: StateTestFiller, pre: Alloc, fork: Fork, key_count: int
) -> None:
    """
    Invalidate the transaction when the approving `VERIFY` frame's state
    budget is one below the first-use charge.
    """
    state_gas = keyed_nonce_first_use(fork) * key_count
    nonce_keys = [NONCE_KEY + index for index in range(key_count)]
    sender = pre.fund_eoa()
    tx = Transaction(
        sender=sender,
        frames=[Frame.verify(state_gas_limit=state_gas - 1)],
        nonce_keys=nonce_keys,
        nonce=0,
        error=TransactionException.TYPE_6_INVALID_FRAME_EXECUTION,
    )
    state_test(pre=pre, tx=tx, post={})


def test_first_use_state_gas_halts_contract_approver(
    state_test: StateTestFiller, pre: Alloc, fork: Fork
) -> None:
    """
    Halt an approval from the sender's code in a `DEFAULT` frame whose
    state budget is one below the first-use charge, so a later `VERIFY`
    frame approves and consumes the key instead.
    """
    first_use = keyed_nonce_first_use(fork)
    approve = Op.APPROVE(0, 0, Spec8141.APPROVE_EXECUTION_AND_PAYMENT)
    approver = pre.deploy_contract(code=approve)
    sender = pre.fund_eoa(delegation=approver)
    approving_frame = Frame(
        mode=Spec8141.MODE_DEFAULT,
        flags=Spec8141.APPROVE_EXECUTION_AND_PAYMENT,
        target=sender,
        state_gas_limit=first_use - 1,
    )
    tx = Transaction(
        sender=sender,
        frames=[approving_frame, Frame.verify()],
        nonce_keys=[NONCE_KEY],
        nonce=0,
        expected_receipt=TransactionReceipt(
            payer=sender,
            frame_receipts=[
                FrameReceipt(status=Spec8141.STATUS_SUCCESS, state_gas_used=0),
                FrameReceipt(
                    status=Spec8141.STATUS_FAILURE,
                    gas_used=approving_frame.gas_limit,
                    state_gas_used=0,
                ),
                FrameReceipt(
                    status=Spec8141.STATUS_SUCCESS,
                    # The failed frame's accesses are discarded, so the
                    # delegate is cold again at the second entry.
                    gas_used=fork.frame_entry_gas_calculator()(
                        target_warm=True, delegated=True
                    )
                    + approve.execution_cost(fork),
                    state_gas_used=first_use,
                ),
            ],
        ),
    )
    state_test(
        pre=pre,
        tx=tx,
        post={
            Spec.NONCE_MANAGER: Account(
                storage={keyed_nonce_slot(sender, NONCE_KEY): 1}
            ),
            sender: Account(nonce=1),
        },
    )


def test_contract_approver_pays_first_use(
    state_test: StateTestFiller, pre: Alloc, fork: Fork
) -> None:
    """
    Approve from the sender's code in a `DEFAULT` frame whose receipt
    carries the first-use charge.
    """
    first_use = keyed_nonce_first_use(fork)
    approve = Op.APPROVE(0, 0, Spec8141.APPROVE_EXECUTION_AND_PAYMENT)
    approver = pre.deploy_contract(code=approve)
    sender = pre.fund_eoa(delegation=approver)
    tx = Transaction(
        sender=sender,
        frames=[
            Frame(
                mode=Spec8141.MODE_DEFAULT,
                flags=Spec8141.APPROVE_EXECUTION_AND_PAYMENT,
                target=sender,
                state_gas_limit=first_use,
            ),
        ],
        nonce_keys=[NONCE_KEY],
        nonce=0,
        expected_receipt=TransactionReceipt(
            payer=sender,
            frame_receipts=[
                FrameReceipt(status=Spec8141.STATUS_SUCCESS, state_gas_used=0),
                FrameReceipt(
                    status=Spec8141.STATUS_SUCCESS,
                    gas_used=fork.frame_entry_gas_calculator()(
                        target_warm=True, delegated=True
                    )
                    + approve.execution_cost(fork),
                    state_gas_used=first_use,
                ),
            ],
        ),
    )
    state_test(
        pre=pre,
        tx=tx,
        post={
            Spec.NONCE_MANAGER: Account(
                storage={keyed_nonce_slot(sender, NONCE_KEY): 1}
            ),
            # A delegated EOA starts at nonce one, having sent its
            # authorization.
            sender: Account(nonce=1),
        },
    )


def test_sponsor_pays_first_use(
    state_test: StateTestFiller, pre: Alloc, fork: Fork
) -> None:
    """
    Charge the sender's first use to the sponsor's `VERIFY` frame, which
    approves payment, and nothing to the sender's execution approval.
    """
    first_use = keyed_nonce_first_use(fork)
    sender = pre.fund_eoa()
    payer = pre.fund_eoa()
    tx = Transaction(
        sender=sender,
        frames=[
            Frame.proof(sender),
            Frame.proof(payer),
            Frame.verify(flags=Spec8141.APPROVE_EXECUTION),
            Frame.verify(flags=Spec8141.APPROVE_PAYMENT, target=payer),
        ],
        nonce_keys=[NONCE_KEY],
        nonce=0,
        expected_receipt=TransactionReceipt(
            payer=payer,
            frame_receipts=[
                FrameReceipt(status=Spec8141.STATUS_SUCCESS, state_gas_used=0),
                FrameReceipt(status=Spec8141.STATUS_SUCCESS, state_gas_used=0),
                default_verify_receipt(fork, 0),
                FrameReceipt(
                    status=Spec8141.STATUS_SUCCESS,
                    gas_used=fork.frame_entry_gas_calculator()(
                        target_warm=False
                    ),
                    state_gas_used=first_use,
                ),
            ],
        ),
    )
    state_test(
        pre=pre,
        tx=tx,
        post={
            Spec.NONCE_MANAGER: Account(
                storage={keyed_nonce_slot(sender, NONCE_KEY): 1}
            ),
            sender: Account(nonce=0),
            payer: Account(nonce=0),
        },
    )


@pytest.mark.parametrize(
    "scopes",
    [
        pytest.param(
            [Spec8141.APPROVE_EXECUTION, Spec8141.APPROVE_PAYMENT],
            id="payment_after_execution",
        ),
        pytest.param(
            [Spec8141.APPROVE_EXECUTION_AND_PAYMENT],
            id="execution_and_payment",
        ),
    ],
)
def test_payment_scope_consumes(
    state_test: StateTestFiller, pre: Alloc, fork: Fork, scopes: List[int]
) -> None:
    """
    Consume the key once, on the payment-scoped `APPROVE`, with no state
    gas charged to an execution-only approval before it.
    """
    first_use = keyed_nonce_first_use(fork)
    approver = pre.deploy_contract(code=delegated_sender_code(Op.STOP))
    sender = pre.fund_eoa(delegation=approver)
    receipts = [
        FrameReceipt(status=Spec8141.STATUS_SUCCESS, state_gas_used=0),
        *[
            FrameReceipt(status=Spec8141.STATUS_SUCCESS, state_gas_used=0)
            for _ in scopes[:-1]
        ],
    ]
    receipts.append(
        FrameReceipt(status=Spec8141.STATUS_SUCCESS, state_gas_used=first_use)
    )
    tx = Transaction(
        sender=sender,
        frames=[Frame.verify(flags=scope) for scope in scopes],
        nonce_keys=[NONCE_KEY],
        nonce=0,
        expected_receipt=TransactionReceipt(
            payer=sender, frame_receipts=receipts
        ),
    )
    state_test(
        pre=pre,
        tx=tx,
        post={
            Spec.NONCE_MANAGER: Account(
                storage={keyed_nonce_slot(sender, NONCE_KEY): 1}
            ),
            sender: Account(nonce=1),
        },
    )


@pytest.mark.pre_alloc_mutable
def test_legacy_nonce_exhaustion_halts_approval(
    state_test: StateTestFiller, pre: Alloc
) -> None:
    """
    Halt a legacy payment approval in a `SENDER` frame whose `CREATE`
    consumed the last nonce, so the frame fails with its gas spent and
    its `CREATE` undone, and a later `VERIFY` frame approves.
    """
    sender_nonce = Spec.MAX_NONCE_SEQ - 1
    frame_index = Op.TXPARAM(Spec8141.TXPARAM_CURRENT_FRAME_INDEX)
    exhauster = pre.deploy_contract(
        code=delegated_sender_code(
            Op.POP(Op.CREATE(0, 0, 0))
            + Op.APPROVE(
                0,
                0,
                Op.FRAMEPARAM(frame_index, Spec8141.FRAMEPARAM_ALLOWED_SCOPE),
            )
        )
    )
    sender = pre.fund_eoa(nonce=sender_nonce, delegation=exhauster)
    exhausting_frame = Frame.sender(flags=Spec8141.APPROVE_PAYMENT)
    tx = Transaction(
        sender=sender,
        frames=[
            Frame.verify(flags=Spec8141.APPROVE_EXECUTION),
            exhausting_frame,
            Frame.verify(flags=Spec8141.APPROVE_PAYMENT),
        ],
        nonce_keys=[],
        nonce=sender_nonce,
        expected_receipt=TransactionReceipt(
            payer=sender,
            frame_receipts=[
                FrameReceipt(status=Spec8141.STATUS_SUCCESS, state_gas_used=0),
                FrameReceipt(status=Spec8141.STATUS_SUCCESS, state_gas_used=0),
                FrameReceipt(
                    status=Spec8141.STATUS_FAILURE,
                    gas_used=exhausting_frame.gas_limit,
                    state_gas_used=0,
                ),
                FrameReceipt(status=Spec8141.STATUS_SUCCESS, state_gas_used=0),
            ],
        ),
    )
    created = compute_create_address(address=sender, nonce=sender_nonce)
    state_test(
        pre=pre,
        tx=tx,
        post={
            sender: Account(nonce=Spec.MAX_NONCE_SEQ),
            created: Account.NONEXISTENT,
            Spec.NONCE_MANAGER: Account(storage={}),
        },
    )


@pytest.mark.pre_alloc_mutable
def test_legacy_nonce_exhaustion_halts_nested_approval(
    state_test: StateTestFiller, pre: Alloc, fork: Fork
) -> None:
    """
    Halt a legacy payment approval made by a nested call after its
    `CREATE` consumed the last nonce: only the call fails, the `SENDER`
    frame succeeds and a later `VERIFY` frame approves.
    """
    sender_nonce = Spec.MAX_NONCE_SEQ - 1
    frame_index = Op.TXPARAM(Spec8141.TXPARAM_CURRENT_FRAME_INDEX)
    nested_work = Op.POP(Op.CREATE(0, 0, 0)) + Op.APPROVE(
        0, 0, Op.FRAMEPARAM(frame_index, Spec8141.FRAMEPARAM_ALLOWED_SCOPE)
    )
    nested_call_gas = nested_work.gas_cost(fork)
    nested_call = Op.CALL(
        gas=nested_call_gas,
        address=Op.ADDRESS,
        args_size=1,
        # The first frame warmed both the sender and its delegate.
        address_warm=True,
        delegated_address=True,
        delegated_address_warm=True,
        new_memory_size=32,
    )
    measure_nested_call = CodeGasMeasure(
        code=nested_call, extra_stack_items=1, sstore_key=SLOT_RESULT
    )
    outer_work = measure_nested_call + Op.SSTORE(SLOT_EXECUTED, 1) + Op.STOP
    exhauster_code = Conditional(
        # Only the nested call has calldata.
        condition=Op.CALLDATASIZE,
        if_true=nested_work,
        if_false=delegated_sender_code(outer_work),
    )
    exhauster = pre.deploy_contract(code=exhauster_code)
    sender = pre.fund_eoa(nonce=sender_nonce, delegation=exhauster)
    tx = Transaction(
        sender=sender,
        frames=[
            Frame.verify(flags=Spec8141.APPROVE_EXECUTION),
            Frame.sender(
                flags=Spec8141.APPROVE_PAYMENT,
                gas_limit=nested_call_gas + exhauster_code.gas_cost(fork),
            ),
            Frame.verify(flags=Spec8141.APPROVE_PAYMENT),
        ],
        nonce_keys=[],
        nonce=sender_nonce,
        expected_receipt=TransactionReceipt(
            payer=sender,
            frame_receipts=[
                FrameReceipt(status=Spec8141.STATUS_SUCCESS, state_gas_used=0),
                FrameReceipt(status=Spec8141.STATUS_SUCCESS, state_gas_used=0),
                # The halted call's `CREATE` state gas is refilled.
                FrameReceipt(
                    status=Spec8141.STATUS_SUCCESS,
                    state_gas_used=outer_work.state_cost(fork),
                ),
                FrameReceipt(status=Spec8141.STATUS_SUCCESS, state_gas_used=0),
            ],
        ),
    )
    created = compute_create_address(address=sender, nonce=sender_nonce)
    state_test(
        pre=pre,
        tx=tx,
        post={
            sender: Account(
                nonce=Spec.MAX_NONCE_SEQ,
                storage={
                    # The halt forfeits all of the call's gas.
                    SLOT_RESULT: nested_call.execution_cost(fork)
                    + nested_call_gas,
                    SLOT_EXECUTED: 1,
                },
            ),
            created: Account.NONEXISTENT,
            Spec.NONCE_MANAGER: Account(storage={}),
        },
    )


def test_nonce_manager_direct_call_reverts(
    state_test: StateTestFiller, pre: Alloc, fork: Fork
) -> None:
    """
    Revert a `CALL` and a `STATICCALL` to the nonce manager with empty
    return data, leaving its code and protocol-written slot in place.
    """
    storage = Storage()
    caller_code = (
        Op.SSTORE(
            storage.store_next(1),
            Op.ADD(1, Op.CALL(address=Spec.NONCE_MANAGER)),
        )
        + Op.SSTORE(storage.store_next(1), Op.ADD(1, Op.RETURNDATASIZE))
        + Op.SSTORE(
            storage.store_next(1),
            Op.ADD(1, Op.STATICCALL(address=Spec.NONCE_MANAGER)),
        )
        + Op.SSTORE(storage.store_next(1), Op.ADD(1, Op.RETURNDATASIZE))
        + Op.SSTORE(
            storage.store_next(len(Spec.NONCE_MANAGER_CODE)),
            Op.EXTCODESIZE(Spec.NONCE_MANAGER),
        )
        + Op.STOP
    )
    caller = pre.deploy_contract(code=caller_code)
    sender = pre.fund_eoa()
    tx = Transaction(
        sender=sender,
        frames=[
            Frame.verify(),
            Frame.default(
                target=caller,
                state_gas_limit=caller_code.state_cost(fork),
            ),
        ],
        nonce_keys=[NONCE_KEY],
        nonce=0,
    )
    state_test(
        pre=pre,
        tx=tx,
        post={
            caller: Account(storage=storage),
            Spec.NONCE_MANAGER: Account(
                nonce=Spec.NONCE_MANAGER_NONCE,
                code=Spec.NONCE_MANAGER_CODE,
                storage={keyed_nonce_slot(sender, NONCE_KEY): 1},
            ),
        },
    )


def test_nonce_manager_stays_cold(
    state_test: StateTestFiller, pre: Alloc, fork: Fork
) -> None:
    """
    Pay the cold access for a `BALANCE` of the nonce manager after a
    keyed approval, which warms nothing.
    """
    first_use = keyed_nonce_first_use(fork)
    measured = Op.BALANCE(address=Spec.NONCE_MANAGER, address_warm=False)
    access_gas = Op.BALANCE(address_warm=False).gas_cost(fork)
    probe_code = CodeGasMeasure(
        code=measured,
        overhead_cost=measured.gas_cost(fork) - access_gas,
        extra_stack_items=1,
        sstore_key=SLOT_RESULT,
    )
    probe = pre.deploy_contract(code=probe_code)
    sender = pre.fund_eoa()
    tx = Transaction(
        sender=sender,
        frames=[Frame.verify(), Frame.default(target=probe)],
        nonce_keys=[NONCE_KEY],
        nonce=0,
        expected_receipt=TransactionReceipt(
            payer=sender,
            frame_receipts=[
                FrameReceipt(status=Spec8141.STATUS_SUCCESS),
                default_verify_receipt(fork, first_use),
                FrameReceipt(
                    status=Spec8141.STATUS_SUCCESS,
                    gas_used=fork.gas_costs().COLD_ACCOUNT_ACCESS
                    + probe_code.execution_cost(fork),
                    state_gas_used=probe_code.state_cost(fork),
                ),
            ],
        ),
    )
    state_test(
        pre=pre,
        tx=tx,
        post={probe: Account(storage={SLOT_RESULT: access_gas})},
    )


@pytest.mark.pre_alloc_mutable
@pytest.mark.parametrize("changed_field", ["keys", "sequence"])
@pytest.mark.parametrize(
    "resign",
    [pytest.param(False, marks=pytest.mark.exception_test), True],
)
def test_signature_binds_nonce_fields(
    state_test: StateTestFiller,
    pre: Alloc,
    changed_field: str,
    resign: bool,
) -> None:
    """Reject changed nonce fields unless the sender signs them again."""
    sender = pre.fund_eoa()
    signed = Transaction(
        sender=sender,
        frames=[Frame.verify()],
        nonce_keys=[NONCE_KEY],
        nonce=0,
    )
    signed.sign()
    changed_keys = (
        [NONCE_KEY, OTHER_KEY] if changed_field == "keys" else [NONCE_KEY]
    )
    changed_seq = 1 if changed_field == "sequence" else 0
    slots = used_key_slots(sender, {NONCE_KEY: 1}) if changed_seq else {}
    if slots:
        nonce_manager_with_slots(pre, slots)
    if resign:
        slots = {
            keyed_nonce_slot(sender, key): changed_seq + 1
            for key in changed_keys
        }
    assert signed.frames is not None
    tx = Transaction(
        sender=sender,
        # Carried over unchanged, the proof frame's signature no longer
        # recovers the signer from the changed digest.
        frames=(
            [Frame.verify()] if resign else [signed.frames[0], Frame.verify()]
        ),
        nonce_keys=changed_keys,
        nonce=changed_seq,
        error=(
            None
            if resign
            else TransactionException.TYPE_6_INVALID_FRAME_EXECUTION
        ),
    )
    state_test(
        pre=pre,
        tx=tx,
        post={
            sender: Account(nonce=0),
            Spec.NONCE_MANAGER: Account(storage=slots),
        },
    )


@pytest.mark.parametrize("revert_outer", [False, True])
def test_nested_approval_follows_enclosing_frame(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    revert_outer: bool,
) -> None:
    """Commit a nested approval only when its enclosing frame succeeds."""
    first_use = keyed_nonce_first_use(fork)
    approver = pre.deploy_contract(
        Conditional(
            condition=Op.CALLDATASIZE,
            if_true=Op.APPROVE(0, 0, Spec8141.APPROVE_EXECUTION_AND_PAYMENT),
            if_false=Op.POP(Op.CALL(address=Op.ADDRESS, args_size=1))
            + (Op.REVERT(0, 0) if revert_outer else Op.STOP),
        )
    )
    sender = pre.fund_eoa(delegation=approver)
    frames = [
        Frame.default(
            target=sender,
            flags=Spec8141.APPROVE_EXECUTION_AND_PAYMENT,
            state_gas_limit=first_use,
        )
    ]
    receipts = [
        FrameReceipt(status=Spec8141.STATUS_SUCCESS, state_gas_used=0),
        FrameReceipt(
            status=Spec8141.STATUS_FAILURE
            if revert_outer
            else Spec8141.STATUS_SUCCESS,
            state_gas_used=0 if revert_outer else first_use,
        ),
    ]
    if revert_outer:
        frames.append(Frame.verify(data=b"\x01", state_gas_limit=first_use))
        receipts.append(
            FrameReceipt(
                status=Spec8141.STATUS_SUCCESS, state_gas_used=first_use
            )
        )
    tx = Transaction(
        sender=sender,
        frames=frames,
        nonce_keys=[NONCE_KEY],
        nonce=0,
        expected_receipt=TransactionReceipt(
            payer=sender, frame_receipts=receipts
        ),
    )
    state_test(
        pre=pre,
        tx=tx,
        post={
            sender: Account(nonce=1),
            Spec.NONCE_MANAGER: Account(
                storage={keyed_nonce_slot(sender, NONCE_KEY): 1}
            ),
        },
    )


@pytest.mark.pre_alloc_mutable
@pytest.mark.parametrize(
    "sender_nonce",
    [
        3,
        Spec.MAX_NONCE_SEQ - 2,
        pytest.param(
            Spec.MAX_NONCE_SEQ - 1,
            id="overflow_halts_verify",
            marks=pytest.mark.exception_test,
        ),
    ],
)
def test_legacy_approval_increments_live_nonce(
    state_test: StateTestFiller, pre: Alloc, sender_nonce: int
) -> None:
    """
    Keep a successful CREATE nonce increment when payment is approved,
    and invalidate the transaction when the approval would overflow it.
    """
    creator = pre.deploy_contract(
        delegated_sender_code(Op.POP(Op.CREATE(0, 0, 0)) + Op.STOP)
    )
    sender = pre.fund_eoa(nonce=sender_nonce, delegation=creator)
    overflows = sender_nonce + 2 > Spec.MAX_NONCE_SEQ
    tx = Transaction(
        sender=sender,
        nonce_keys=[],
        nonce=sender_nonce,
        frames=[
            Frame.verify(flags=Spec8141.APPROVE_EXECUTION),
            Frame.sender(),
            Frame.verify(flags=Spec8141.APPROVE_PAYMENT),
        ],
        error=(
            TransactionException.TYPE_6_INVALID_FRAME_EXECUTION
            if overflows
            else None
        ),
    )
    if not overflows:
        tx.expected_receipt = TransactionReceipt(
            payer=sender,
            frame_receipts=[
                FrameReceipt(status=Spec8141.STATUS_SUCCESS) for _ in range(4)
            ],
        )
    created = compute_create_address(address=sender, nonce=sender_nonce)
    state_test(
        pre=pre,
        tx=tx,
        post={
            sender: Account(
                nonce=sender_nonce if overflows else sender_nonce + 2
            ),
            created: Account.NONEXISTENT if overflows else Account(nonce=1),
            Spec.NONCE_MANAGER: Account(storage={}),
        },
    )
