"""Benchmark different transaction types."""

import bisect
import math
import random
from dataclasses import dataclass
from typing import Generator, Tuple

import pytest
from execution_testing import (
    AccessList,
    Account,
    Address,
    Alloc,
    AuthorizationTuple,
    BenchmarkTestFiller,
    Block,
    DelegationDesignation,
    Fork,
    Hash,
    Op,
    RecipientType,
    RefundTypes,
    Transaction,
)


def test_empty_block(
    benchmark_test: BenchmarkTestFiller,
) -> None:
    """Test running an empty block as a baseline for fixed proving costs."""
    benchmark_test(
        blocks=[Block(txs=[])],
        expected_benchmark_gas_used=0,
    )


@pytest.fixture
def intrinsic_cost(fork: Fork) -> int:
    """Transaction intrinsic cost."""
    intrinsic_cost = fork.transaction_intrinsic_cost_calculator()
    return intrinsic_cost()


def get_distinct_sender_list(pre: Alloc) -> Generator[Address, None, None]:
    """Get a list of distinct sender accounts."""
    while True:
        yield pre.fund_eoa()


def get_distinct_receiver_list(
    pre: Alloc,
    balance: int,
    delegation: Address | None = None,
) -> Generator[Address, None, None]:
    """Get a list of distinct receiver accounts."""
    while True:
        yield pre.fund_eoa(balance, delegation=delegation)


def get_single_sender_list(pre: Alloc) -> Generator[Address, None, None]:
    """Get a list of single sender accounts."""
    sender = pre.fund_eoa()
    while True:
        yield sender


def get_single_receiver_list(
    pre: Alloc,
    balance: int,
    delegation: Address | None = None,
) -> Generator[Address, None, None]:
    """Get a list of single receiver accounts."""
    receiver = pre.fund_eoa(balance, delegation=delegation)
    while True:
        yield receiver


@dataclass(frozen=True)
class ReceiverAccountType:
    """Receiver account type for ether transfer benchmarks."""

    balance: int
    delegated: bool


@pytest.fixture
def ether_transfer_case(
    case_id: str,
    pre: Alloc,
    receiver_account_type: ReceiverAccountType,
) -> Tuple[Generator[Address, None, None], Generator[Address, None, None]]:
    """Generate sender and receiver generators based on the test case."""
    balance = receiver_account_type.balance
    delegation = (
        pre.deploy_contract(code=Op.STOP)
        if receiver_account_type.delegated
        else None
    )

    if case_id == "a_to_a":
        """Sending to self."""
        senders = get_single_sender_list(pre)
        receivers = senders

    elif case_id == "a_to_b":
        """One sender → one receiver."""
        senders = get_single_sender_list(pre)
        receivers = get_single_receiver_list(pre, balance, delegation)

    elif case_id == "diff_acc_to_b":
        """Multiple senders → one receiver."""
        senders = get_distinct_sender_list(pre)
        receivers = get_single_receiver_list(pre, balance, delegation)

    elif case_id == "a_to_diff_acc":
        """One sender → multiple receivers."""
        senders = get_single_sender_list(pre)
        receivers = get_distinct_receiver_list(pre, balance, delegation)

    elif case_id == "diff_acc_to_diff_acc":
        """Multiple senders → multiple receivers."""
        senders = get_distinct_sender_list(pre)
        receivers = get_distinct_receiver_list(pre, balance, delegation)

    else:
        raise ValueError(f"Unknown case: {case_id}")

    return senders, receivers


@pytest.mark.parametrize(
    "case_id",
    [
        "a_to_a",
        "a_to_b",
        "diff_acc_to_b",
        "a_to_diff_acc",
        "diff_acc_to_diff_acc",
    ],
)
@pytest.mark.parametrize("transfer_amount", [0, 1])
@pytest.mark.parametrize(
    "receiver_account_type",
    [
        pytest.param(
            ReceiverAccountType(balance=0, delegated=False),
            id="empty_account",
        ),
        pytest.param(
            ReceiverAccountType(balance=1, delegated=False),
            id="non_empty_account",
        ),
        pytest.param(
            ReceiverAccountType(balance=0, delegated=True),
            id="delegated_account",
        ),
    ],
)
@pytest.mark.parametrize("warm_access", [False, True])
@pytest.mark.filter_combinations(
    lambda case_id, receiver_account_type, **_: (
        case_id != "a_to_a" or receiver_account_type.balance > 0
    ),
    reason="sending to self has no receiver account",
)
@pytest.mark.filter_combinations(
    lambda case_id, transfer_amount, receiver_account_type, **_: not (
        case_id == "a_to_b"
        and transfer_amount > 0
        and receiver_account_type.balance == 0
        and not receiver_account_type.delegated
    ),
    reason="only the first transfer creates the single receiver",
)
def test_ether_transfers(
    benchmark_test: BenchmarkTestFiller,
    pre: Alloc,
    case_id: str,
    receiver_account_type: ReceiverAccountType,
    transfer_amount: int,
    fork: Fork,
    gas_benchmark_value: int,
    warm_access: bool,
    ether_transfer_case: Tuple[
        Generator[Address, None, None], Generator[Address, None, None]
    ],
) -> None:
    """
    Single test for ether transfer scenarios.

    Scenarios:
    - a_to_a: one sender → one sender
    - a_to_b: one sender → one receiver
    - diff_acc_to_b: multiple senders → one receiver
    - a_to_diff_acc: one sender → multiple receivers
    - diff_acc_to_diff_acc: multiple senders → multiple receivers

    When warm_access is True, each transaction includes an access list
    entry for the receiver to warm the account before the transfer.
    """
    senders, receivers = ether_transfer_case

    balance = receiver_account_type.balance
    sends_value = transfer_amount > 0
    distinct_receivers = case_id in ("a_to_diff_acc", "diff_acc_to_diff_acc")

    if case_id == "a_to_a":
        recipient_type = RecipientType.SELF
    elif receiver_account_type.delegated:
        recipient_type = RecipientType.DELEGATION_7702
    else:
        recipient_type = RecipientType.CONTRACT

    warm_list = (
        [AccessList(address=Address(0x100), storage_keys=[])]
        if warm_access
        else None
    )

    transfer_cost = fork.transaction_intrinsic_cost_calculator()(
        access_list=warm_list,
        sends_value=sends_value,
        recipient_type=recipient_type,
    ) + fork.transaction_top_frame_execution_gas(
        sends_value=sends_value,
        recipient_type=recipient_type,
    )

    creates_account = (
        sends_value
        and balance == 0
        and not receiver_account_type.delegated
        and recipient_type != RecipientType.SELF
    )

    new_account_cost = (
        fork.transaction_top_frame_state_gas(
            sends_value=True,
            recipient_type=RecipientType.EMPTY_ACCOUNT,
        )
        if creates_account
        else 0
    )

    txs = []
    token_transfers: dict[Address, int] = {}

    gas_used = 0
    tx_index = 0
    while True:
        creating = creates_account and (distinct_receivers or tx_index == 0)
        tx_cost = transfer_cost + (new_account_cost if creating else 0)
        if gas_used + tx_cost > gas_benchmark_value:
            break

        gas_used += tx_cost

        receiver = next(receivers)
        token_transfers[receiver] = (
            token_transfers.get(receiver, 0) + transfer_amount
        )

        txs.append(
            Transaction(
                to=receiver,
                value=transfer_amount,
                gas_limit=tx_cost,
                sender=next(senders),
                access_list=(
                    [AccessList(address=receiver, storage_keys=[])]
                    if warm_access
                    else None
                ),
            )
        )
        tx_index += 1

    post_state = (
        {}
        if recipient_type == RecipientType.SELF
        else {
            receiver: Account(balance=balance + transferred_amount)
            for receiver, transferred_amount in token_transfers.items()
            if balance + transferred_amount > 0
        }
    )

    benchmark_test(
        pre=pre,
        post=post_state,
        blocks=[Block(txs=txs)],
        expected_benchmark_gas_used=gas_used,
    )


@pytest.mark.with_all_precompiles
def test_ether_transfers_to_precompile(
    benchmark_test: BenchmarkTestFiller,
    pre: Alloc,
    precompile: int,
    fork: Fork,
    gas_benchmark_value: int,
) -> None:
    """Test a block full of ether transfers to a precompile address."""
    # Fund the precompile so it exists, as on mainnet, and a value transfer
    # pays the EIP-2780 value-transfer charge but never the new-account
    # state gas.
    pre.fund_address(Address(precompile), 1, minimum_balance=True)
    iteration_cost = fork.transaction_intrinsic_cost_calculator()(
        sends_value=True,
        recipient_type=RecipientType.PRECOMPILE,
    )
    iteration_count = gas_benchmark_value // iteration_cost
    txs = []
    for _ in range(iteration_count):
        txs.append(
            Transaction(
                to=Address(precompile),
                value=1,
                gas_limit=iteration_cost,
                sender=pre.fund_eoa(),
            )
        )

    benchmark_test(
        pre=pre,
        blocks=[Block(txs=txs)],
        expected_benchmark_gas_used=iteration_count * iteration_cost,
    )


def calldata_generator(
    gas_amount: int,
    zero_byte: int,
    fork: Fork,
) -> bytes:
    """Calculate the calldata based on the gas amount and zero byte."""
    # Gas cost calculation based on EIP-7683: (https://eips.ethereum.org/EIPS/eip-7683)
    #
    #   tx.gasUsed = 21000 + max(
    #       TX_DATA_TOKEN_STANDARD * tokens_in_calldata
    #       + execution_gas_used
    #       + isContractCreation * (32000 +
    #                                 INITCODE_WORD_COST * words(calldata)),
    #       TX_DATA_TOKEN_FLOOR * tokens_in_calldata)
    #
    # Simplified in this test case:
    # - No execution gas used (no opcodes are executed)
    # - Not a contract creation (no initcode)
    #
    # Therefore:
    #   max_token_cost =
    #       max(TX_DATA_TOKEN_STANDARD, TX_DATA_TOKEN_FLOOR)
    #   tx.gasUsed = 21000 + tokens_in_calldata * max_token_cost
    #
    byte_data = b"\x00" if zero_byte else b"\xff"
    gas_per_byte = fork.calldata_gas_calculator()(data=byte_data, floor=True)
    return byte_data * (gas_amount // gas_per_byte)


@pytest.mark.parametrize("zero_byte", [True, False])
def test_block_full_data(
    benchmark_test: BenchmarkTestFiller,
    pre: Alloc,
    zero_byte: bool,
    intrinsic_cost: int,
    gas_benchmark_value: int,
    tx_gas_limit: int,
    fork: Fork,
) -> None:
    """Test a block full of calldata, respecting RLP size limits."""
    iteration_count = math.ceil(gas_benchmark_value / tx_gas_limit)

    # check for EIP-7934 block RLP size limit and cap gas to stay under it
    block_rlp_limit = fork.block_rlp_size_limit()
    effective_gas = gas_benchmark_value

    if block_rlp_limit:
        # Max calldata bytes at 99% of limit (Osaka: 8,388,608 * 0.99 ≈ 8.3 MB)
        safe_calldata_bytes = int(block_rlp_limit * 0.99)

        gas_per_byte = fork.calldata_gas_calculator()(
            data=b"\x00" if zero_byte else b"\xff", floor=True
        )
        # For zero bytes: 8.3MB * 10 = 83M gas just for calldata
        max_calldata_gas = safe_calldata_bytes * gas_per_byte
        # Add intrinsic cost per tx (Osaka): 83M + 6 txs * 21k ≈ 83.1M total
        rlp_limited_gas = max_calldata_gas + iteration_count * intrinsic_cost

        # use the min between benchmark target and the RLP limit
        effective_gas = min(gas_benchmark_value, rlp_limited_gas)

    gas_remaining = effective_gas
    total_gas_used = 0
    txs = []
    for _ in range(iteration_count):
        if gas_remaining <= intrinsic_cost:
            break
        gas_available = min(tx_gas_limit, gas_remaining) - intrinsic_cost
        data = calldata_generator(
            gas_available,
            zero_byte,
            fork,
        )

        total_gas_used += fork.transaction_intrinsic_cost_calculator()(
            calldata=data
        )
        gas_remaining -= gas_available + intrinsic_cost

        txs.append(
            Transaction(
                to=pre.fund_eoa(),
                data=data,
                gas_limit=gas_available + intrinsic_cost,
                sender=pre.fund_eoa(),
            )
        )

    benchmark_test(
        blocks=[Block(txs=txs)],
        expected_benchmark_gas_used=total_gas_used,
    )


def test_block_full_access_list_and_data(
    benchmark_test: BenchmarkTestFiller,
    pre: Alloc,
    fork: Fork,
    gas_benchmark_value: int,
    tx_gas_limit: int,
) -> None:
    """
    Test a block whose gas goes entirely into transaction payload.

    Every transaction carries an access list plus calldata, and runs no
    code, so its whole gas limit is intrinsic gas.
    """
    access_address = pre.fund_eoa()
    intrinsic_calculator = fork.transaction_intrinsic_cost_calculator()
    calldata_gas_calculator = fork.calldata_gas_calculator()

    def unit_gas(byte_count: int, units: int) -> int:
        """Return the gas one more key plus its calldata bytes adds."""

        def cost(count: int) -> int:
            return intrinsic_calculator(
                calldata=b"\xff" * byte_count * count,
                access_list=[
                    AccessList(
                        address=access_address,
                        storage_keys=[Hash(i) for i in range(count)],
                    )
                ],
            )

        return cost(units + 1) - cost(units)

    byte_gas = calldata_gas_calculator(data=b"\xff")
    byte_floor_gas = calldata_gas_calculator(data=b"\xff", floor=True)
    key_gas = unit_gas(0, 1)

    bytes_per_key = len(Hash(0))
    if byte_floor_gas > byte_gas:
        # Pairing each key with the byte count where the floor dimension
        # overtakes the execution one carries the most calldata per gas.
        # The key's floor share is measured over a whole transaction,
        # below which the fixed base decides which dimension binds.
        byte_step = byte_floor_gas - byte_gas
        floor_bound_bytes = key_gas // byte_step + 1
        key_floor_gas = (
            unit_gas(floor_bound_bytes, tx_gas_limit // key_gas)
            - floor_bound_bytes * byte_floor_gas
        )
        bytes_per_key = (key_gas - key_floor_gas) // byte_step

    gas_per_unit = key_gas + bytes_per_key * byte_gas
    total_units = gas_benchmark_value // gas_per_unit
    block_rlp_limit = fork.block_rlp_size_limit()
    if block_rlp_limit:
        # Each unit adds its calldata bytes plus its RLP-encoded storage
        # key, which carries a one-byte length prefix.
        bytes_per_unit = bytes_per_key + len(Hash(0)) + 1
        total_units = min(
            total_units, int(block_rlp_limit * 0.99) // bytes_per_unit
        )

    keys = [Hash(i) for i in range(total_units)]
    # A zero byte is charged the cheaper standard rate, which would make a
    # payload's cost depend on which slice of the pool it takes.
    pool = random.Random(42).randbytes(bytes_per_key * total_units)
    calldata_pool = bytes(byte or 1 for byte in pool)
    unit_counts = range(min(tx_gas_limit // gas_per_unit, total_units) + 1)

    def payload_cost(units: int) -> int:
        return intrinsic_calculator(
            calldata=calldata_pool[: bytes_per_key * units],
            access_list=[
                AccessList(address=access_address, storage_keys=keys[:units])
            ],
        )

    min_tx_gas = payload_cost(1)
    gas_remaining = gas_benchmark_value
    units_used = 0
    txs = []
    while gas_remaining >= min_tx_gas and units_used < total_units:
        units = min(
            bisect.bisect_right(
                unit_counts, min(tx_gas_limit, gas_remaining), key=payload_cost
            )
            - 1,
            total_units - units_used,
        )
        unit_end = units_used + units
        tx_gas = payload_cost(units)
        txs.append(
            Transaction(
                to=pre.fund_eoa(amount=0),
                data=calldata_pool[
                    bytes_per_key * units_used : bytes_per_key * unit_end
                ],
                gas_limit=tx_gas,
                sender=pre.fund_eoa(),
                access_list=[
                    AccessList(
                        address=access_address,
                        storage_keys=keys[units_used:unit_end],
                    )
                ],
            )
        )
        gas_remaining -= tx_gas
        units_used = unit_end

    benchmark_test(
        blocks=[Block(txs=txs)],
        expected_benchmark_gas_used=gas_benchmark_value - gas_remaining,
    )


@pytest.mark.parametrize("empty_authority", [True, False])
def test_auth_transaction(
    benchmark_test: BenchmarkTestFiller,
    pre: Alloc,
    fork: Fork,
    gas_benchmark_value: int,
    tx_gas_limit: int,
    empty_authority: bool,
) -> None:
    """
    Benchmark authorizations that set the delegation of an account.

    A nonempty authority is already delegated, so replacing its delegation
    charges no state gas.
    """
    intrinsic_calc = fork.transaction_intrinsic_cost_calculator()
    base_gas = intrinsic_calc()
    authorization = AuthorizationTuple(
        address=0,
        v=0,
        creates_account=empty_authority,
        writes_delegation=empty_authority,
    )
    auth_gas = (
        intrinsic_calc(authorization_list_or_count=1)
        - base_gas
        + fork.transaction_top_frame_gas_calculator()(
            authorizations=[authorization]
        )
    )
    auth_state_gas = fork.transaction_top_frame_state_gas(
        authorizations=[authorization]
    )
    auth_refund = (
        fork.gas_costs().REFUND_AUTH_PER_EXISTING_ACCOUNT
        if not empty_authority
        and RefundTypes.AUTHORIZATION_EXISTING_AUTHORITY in fork.refund_types()
        else 0
    )

    sender = pre.fund_eoa()
    receiver = pre.fund_eoa(amount=1)
    gas_remaining = gas_benchmark_value
    gas_used = 0
    txs = []
    post: dict[Address, Account] = {}
    while gas_remaining >= base_gas + auth_gas:
        auth_count = (min(gas_remaining, tx_gas_limit) - base_gas) // auth_gas
        authorizations = []
        for _ in range(auth_count):
            signer = pre.fund_eoa(
                amount=0, delegation=None if empty_authority else "Self"
            )
            # Clients store delegations by code hash: use distinct targets.
            target = pre.nonexistent_account()
            authorizations.append(
                AuthorizationTuple(
                    address=target, nonce=signer.nonce, signer=signer
                )
            )
            post[signer] = Account(
                nonce=signer.nonce + 1,
                code=DelegationDesignation.ECDSA_ENABLED.designate(target),
            )
        gas_limit = base_gas + auth_count * auth_gas
        txs.append(
            Transaction(
                to=receiver,
                gas_limit=gas_limit,
                sender=sender,
                authorization_list=authorizations,
            )
        )
        refund = min(
            auth_count * auth_refund, gas_limit // fork.max_refund_quotient()
        )
        tx_gas_used = gas_limit - refund
        gas_used += tx_gas_used
        # The block gas is the larger of the execution and state gas.
        state_gas = auth_count * auth_state_gas
        gas_remaining -= max(tx_gas_used - state_gas, state_gas)

    benchmark_test(
        post=post,
        blocks=[Block(txs=txs)],
        expected_benchmark_gas_used=gas_used,
    )


def test_contract_creation(
    benchmark_test: BenchmarkTestFiller,
    pre: Alloc,
    fork: Fork,
    gas_benchmark_value: int,
) -> None:
    """
    Benchmark contract creations via transactions.

    The created addresses are funded in advance, so creating them charges no
    state gas.
    """
    initcode = Op.STOP
    tx_gas = fork.transaction_intrinsic_cost_calculator()(
        calldata=initcode, contract_creation=True, sends_value=True
    )

    sender = pre.fund_eoa()
    txs = []
    post = {}
    for _ in range(gas_benchmark_value // tx_gas):
        tx = Transaction(
            to=None,
            data=initcode,
            value=1,
            gas_limit=tx_gas,
            sender=sender,
        )
        txs.append(tx)
        pre.fund_address(tx.created_contract, 1)
        post[tx.created_contract] = Account(nonce=1, balance=2)

    benchmark_test(
        post=post,
        blocks=[Block(txs=txs)],
        expected_benchmark_gas_used=len(txs) * tx_gas,
    )
