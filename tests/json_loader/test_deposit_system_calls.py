"""Check the draft deposit allocation and system call framing."""

import json

import pytest
from ethereum_types.bytes import Bytes32
from ethereum_types.numeric import U64, U256, Uint
from execution_testing import Op
from execution_testing.forks.bytecode import (
    load_contract_bytecode,
    load_contract_resource,
)

from ethereum.crypto.hash import keccak256
from ethereum.exceptions import InvalidBlock
from ethereum.forks.bogota.block_access_lists import (
    BlockAccessListBuilder,
    build_block_access_list,
)
from ethereum.forks.bogota.deposits import (
    collect_deposit_requests,
    deposit_registry_values,
    install_deposit_contract,
    reset_deposit_counters,
    set_deposit_inhibited,
)
from ethereum.forks.bogota.fork import (
    SYSTEM_ADDRESS,
    process_checked_system_transaction,
)
from ethereum.forks.bogota.fork_types import ExecutionGas, StateGas
from ethereum.forks.bogota.registry_backfill import (
    BACKFILL_BATCH_SIZE,
    apply_registry_backfill_batch,
)
from ethereum.forks.bogota.state_tracker import (
    BlockState,
    TransactionState,
    get_account,
    get_code,
    get_storage,
    incorporate_tx_into_block,
    set_account_balance,
    set_code,
    set_storage,
)
from ethereum.forks.bogota.system_registry import install_system_registry
from ethereum.forks.bogota.vm import (
    BlockEnvironment,
    BlockOutput,
    TopLevelContext,
    TransactionEnvironment,
)
from ethereum.forks.bogota.vm.interpreter import (
    TransactionOutput,
    process_top_level,
)
from ethereum.state import Address, BlockDiff
from ethereum.state_mpt import State, apply_changes_to_state, state_root

DEPOSIT = Address(bytes.fromhex("00" * 18 + "8394"))
ZERO = Bytes32(bytes(32))
REGISTRY = Address(bytes.fromhex("00" * 18 + "8395"))
VERIFIER = Address(bytes.fromhex("0435cdb9d078c10dd7bf49838f916c1a260c8483"))
DEPOSITOR = Address(bytes.fromhex("00" * 19 + "42"))
CONTRACTS = "execution_testing.forks.forks.eips.bogota.eip_8483"
ONE_ETH = 10**18


@pytest.fixture
def pre_state() -> State:
    """Return the pre-execution state for the block."""
    return State()


@pytest.fixture
def block_env(pre_state: State) -> BlockEnvironment:
    """Start an empty block with the default system call access index."""
    return BlockEnvironment(
        chain_id=U64(1),
        state=BlockState(pre_state),
        block_gas_limit=Uint(30_000_000),
        block_hashes=[ZERO],
        coinbase=Address(bytes(20)),
        number=Uint(1),
        base_fee_per_gas=Uint(1),
        time=U256(1),
        prev_randao=ZERO,
        excess_blob_gas=U64(0),
        parent_beacon_block_root=ZERO,
        block_access_list_builder=BlockAccessListBuilder(),
        slot_number=U64(1),
    )


def test_system_registry_predeployment(
    pre_state: State, block_env: BlockEnvironment
) -> None:
    """Commit migrated markers to the pre-state without writing the BAL."""
    runtime = load_contract_bytecode(CONTRACTS, "system_registry.bin")
    validator_key = bytes(range(40))
    builder_key = bytes(range(40, 80))
    stale_grant = keccak256(
        DEPOSITOR.rjust(32, b"\0") + (1).to_bytes(32, "big")
    )
    apply_changes_to_state(
        pre_state,
        BlockDiff(storage_changes={REGISTRY: {stale_grant: U256(1)}}),
    )
    initial_root = state_root(pre_state)
    with pytest.raises(InvalidBlock, match="Empty system registry runtime"):
        install_system_registry(pre_state, REGISTRY, b"", {})
    with pytest.raises(InvalidBlock, match="Invalid migrated XMSS key size"):
        deposit_registry_values((validator_key,), (b"",))
    assert state_root(pre_state) == initial_root
    assert pre_state.get_storage(REGISTRY, stale_grant) == U256(1)

    values = deposit_registry_values((validator_key,), (builder_key,))
    unrelated_key = Bytes32(b"\x42" * 32)
    values[unrelated_key] = U256(123)
    install_system_registry(pre_state, REGISTRY, runtime, values)
    unrelated_slot = keccak256(unrelated_key + bytes(32))
    assert pre_state.get_storage(REGISTRY, unrelated_slot) == U256(123)
    account = pre_state.get_account_optional(REGISTRY)
    assert account is not None
    assert account.nonce == Uint(1)
    assert pre_state.get_code(account.code_hash) == runtime
    assert state_root(pre_state) != initial_root
    assert pre_state.get_storage(REGISTRY, stale_grant) == U256(0)
    authority = SYSTEM_ADDRESS.rjust(32, b"\0") + (1).to_bytes(32, "big")
    assert pre_state.get_storage(REGISTRY, keccak256(authority)) == U256(1)
    assert not build_block_access_list(
        block_env.block_access_list_builder, block_env.state
    )
    get_value = keccak256(b"getValue(bytes32)")[:4]
    for role, key, expected in (
        (b"validator", validator_key, 1),
        (b"builder", builder_key, 1),
        (b"validator", builder_key, 0),
        (b"builder", validator_key, 0),
    ):
        domain = keccak256(b"PQ " + role + b" key occupancy v1")
        registry_key = keccak256(domain + key)
        slot = keccak256(registry_key + bytes(32))
        assert pre_state.get_storage(REGISTRY, slot) == U256(expected)
        result = process_checked_system_transaction(
            block_env, REGISTRY, get_value + registry_key
        )
        assert result.return_data == expected.to_bytes(32, "big")
    with pytest.raises(InvalidBlock, match="already occupied"):
        install_system_registry(pre_state, REGISTRY, runtime, {})


def test_deposit_allocation_and_system_call_framing(
    block_env: BlockEnvironment,
) -> None:
    """Observe the raw call sent by each checked system hook."""
    runtime = bytes(
        Op.SSTORE(1, Op.CALLDATALOAD(0))
        + Op.SSTORE(2, Op.CALLER)
        + Op.SSTORE(3, Op.CALLVALUE)
        + Op.SSTORE(4, Op.CALLDATASIZE)
        + Op.STOP
    )
    install_deposit_contract(block_env, DEPOSIT, runtime)
    state = TransactionState(parent=block_env.state)
    account = get_account(state, DEPOSIT)
    assert account.nonce == Uint(1)
    assert get_code(state, account.code_hash) == runtime
    assert get_storage(state, DEPOSIT, ZERO) == U256(1)
    with pytest.raises(InvalidBlock, match="already occupied"):
        install_deposit_contract(block_env, DEPOSIT, runtime)

    def storage(slot: int) -> U256:
        state = TransactionState(parent=block_env.state)
        return get_storage(state, DEPOSIT, Bytes32(slot.to_bytes(32, "big")))

    set_deposit_inhibited(block_env, DEPOSIT, False)
    assert storage(1) == U256.from_be_bytes(b"\x80\x00".ljust(32, b"\0"))
    assert storage(4) == U256(2)
    set_deposit_inhibited(block_env, DEPOSIT, True)
    assert storage(1) == U256.from_be_bytes(b"\x80\x01".ljust(32, b"\0"))
    assert storage(4) == U256(2)

    reset_deposit_counters(block_env, DEPOSIT)
    assert storage(1) == U256(0)
    assert storage(2) == U256.from_be_bytes(SYSTEM_ADDRESS)
    assert storage(3) == U256(0)
    assert storage(4) == U256(0)


def test_reset_rejects_missing_code(block_env: BlockEnvironment) -> None:
    """Fail a reset directed to an address without deposit code."""
    with pytest.raises(InvalidBlock, match="does not contain code"):
        reset_deposit_counters(block_env, DEPOSIT)


@pytest.mark.parametrize(
    ("runtime", "error"),
    [
        (bytes(Op.REVERT(0, 0)), "call failed"),
        (bytes(Op.RETURN(0, 1)), "Unexpected deposit system call output"),
        (
            bytes(Op.LOG0(0, 0) + Op.STOP),
            "Unexpected deposit system call output",
        ),
    ],
)
def test_reset_requires_empty_success(
    block_env: BlockEnvironment, runtime: bytes, error: str
) -> None:
    """Reject reset failures, return data, and system call logs."""
    install_deposit_contract(block_env, DEPOSIT, runtime)
    with pytest.raises(InvalidBlock, match=error):
        reset_deposit_counters(block_env, DEPOSIT)


@pytest.mark.parametrize("inhibited", [False, True])
def test_sys_asm_deposit_admission_and_reset(
    block_env: BlockEnvironment, inhibited: bool
) -> None:
    """Reset each role's count while preserving the admission flag."""
    runtime = load_contract_bytecode(
        CONTRACTS,
        "eip8394_deposit_registry.bin",
    )
    install_deposit_contract(block_env, DEPOSIT, runtime)

    def remaining(tag: bytes) -> int:
        output = process_checked_system_transaction(block_env, DEPOSIT, tag)
        assert not output.logs
        assert len(output.return_data) == 32
        return int.from_bytes(output.return_data, "big")

    assert remaining(b"\x81") == remaining(b"\x82") == 0
    set_deposit_inhibited(block_env, DEPOSIT, False)

    # Model two different workloads before the system reset.
    counts = TransactionState(parent=block_env.state)
    for slot, count in ((1, 64), (2, 19)):
        set_storage(counts, DEPOSIT, Bytes32(slot.to_bytes(32)), U256(count))
    incorporate_tx_into_block(counts, block_env.block_access_list_builder)
    assert remaining(b"\x81") == 0
    assert remaining(b"\x82") == 45

    set_deposit_inhibited(block_env, DEPOSIT, inhibited)
    reset_deposit_counters(block_env, DEPOSIT)
    expected = 0 if inhibited else 64
    assert remaining(b"\x81") == remaining(b"\x82") == expected

    set_deposit_inhibited(block_env, DEPOSIT, False)
    assert remaining(b"\x81") == remaining(b"\x82") == 64


def _send_deposit(
    block_env: BlockEnvironment, calldata: bytes, value: int = ONE_ETH
) -> TransactionOutput:
    """Execute a call from a funded user."""
    state = TransactionState(parent=block_env.state)
    output = process_top_level(
        block_env,
        TransactionEnvironment(
            origin=DEPOSITOR,
            gas_limit=Uint(5_000_000),
            effective_gas_price=Uint(1),
            execution_gas_grant=ExecutionGas(Uint(4_000_000)),
            state_gas_reservoir=StateGas(Uint(1_000_000)),
            calldata_floor=Uint(0),
            access_list_addresses=set(),
            access_list_storage_keys=set(),
            accounts_with_paid_writes={DEPOSITOR, DEPOSIT},
            state=state,
            blob_versioned_hashes=(),
            authorizations=(),
            index_in_block=None,
            tx_hash=None,
            top_level_context=TopLevelContext(
                recipient=DEPOSIT,
                is_create=False,
                data=calldata,
                value=U256(value),
            ),
            frame_context=None,
        ),
    )
    incorporate_tx_into_block(state, block_env.block_access_list_builder)
    return output


def test_signed_deposits_and_registry_admission(
    pre_state: State,
    block_env: BlockEnvironment,
) -> None:
    """Execute validator finalization, a builder deposit, and both top-ups."""
    install_system_registry(
        pre_state,
        REGISTRY,
        load_contract_bytecode(CONTRACTS, "system_registry.bin"),
        {},
    )
    prestate = TransactionState(parent=block_env.state)
    set_account_balance(prestate, DEPOSITOR, U256(10 * ONE_ETH))
    set_code(
        prestate,
        VERIFIER,
        load_contract_bytecode(CONTRACTS, "leanxmss_verifier.bin"),
    )
    incorporate_tx_into_block(prestate, block_env.block_access_list_builder)

    runtime = load_contract_bytecode(CONTRACTS, "eip8394_deposit_registry.bin")
    install_deposit_contract(block_env, DEPOSIT, runtime)
    set_deposit_inhibited(block_env, DEPOSIT, False)
    proofs = json.loads(
        load_contract_resource(CONTRACTS, "eip8394_deposit_proofs.json")
    )
    assert int(block_env.chain_id) == proofs["chain_id"]
    block_output = BlockOutput()
    expected = []
    expected_top_ups = []
    for vector in proofs["vectors"]:
        tag = bytes([vector["operation"]])
        config = bytes.fromhex(vector["configuration"])
        proof = bytes.fromhex(vector["proof"])
        record = config + (ONE_ETH // 10**9).to_bytes(8, "little")
        top_up = bytes([vector["operation"] + 2]) + record[:40] + record[-8:]
        unknown_top_up = _send_deposit(block_env, top_up)
        assert unknown_top_up.error is not None
        assert not unknown_top_up.logs

        if tag == b"\x07":
            reservation = b"\x0b" + config
            missing_grant = _send_deposit(block_env, reservation + proof, 0)
            assert missing_grant.error is not None
            assert not missing_grant.logs
            grant = (
                keccak256(b"setAuthority(address,bool)")[:4]
                + DEPOSIT.rjust(32, b"\0")
                + (1).to_bytes(32)
            )
            process_checked_system_transaction(block_env, REGISTRY, grant)
            reserved = _send_deposit(block_env, reservation + proof, 0)
            assert reserved.error is None
            assert [log.data for log in reserved.logs] == [reservation]
            block_output.block_logs += reserved.logs
            assert collect_deposit_requests(block_output, DEPOSIT) == []
            premature_top_up = _send_deposit(block_env, top_up)
            assert premature_top_up.error is not None
            assert not premature_top_up.logs
            calldata = b"\x0c" + record
        else:
            calldata = tag + record + proof

        output = _send_deposit(block_env, calldata)
        assert output.error is None
        assert [log.data for log in output.logs if log.address == DEPOSIT] == [
            tag + record
        ]
        block_output.block_logs += output.logs
        expected.append(tag + record)

        funded_top_up = _send_deposit(block_env, top_up)
        assert funded_top_up.error is None
        block_output.block_logs += funded_top_up.logs
        expected_top_ups.append(top_up)

        repeated = _send_deposit(block_env, calldata)
        assert repeated.error is not None
        assert not repeated.logs

    assert collect_deposit_requests(block_output, DEPOSIT) == (
        expected + expected_top_ups
    )
    for getter in (b"\x81", b"\x82"):
        output = process_checked_system_transaction(block_env, DEPOSIT, getter)
        assert int.from_bytes(output.return_data, "big") == 62


@pytest.mark.parametrize("malformed_final_batch", [False, True])
def test_authenticated_registry_backfill(
    pre_state: State, block_env: BlockEnvironment, malformed_final_batch: bool
) -> None:
    """Authenticate padded batches and exercise atomic rollback in the EVM."""
    migrator = Address(bytes.fromhex("00" * 18 + "8591"))
    validator_keys = [
        i.to_bytes(40, "big") for i in range(BACKFILL_BATCH_SIZE)
    ]
    builder_key = bytes(range(40))
    first = b"".join(b"\x00" + key for key in validator_keys)
    second = b"".join(b"\x01" + key for key in validator_keys)
    last = b"\x01" + builder_key
    if malformed_final_batch:
        last += b"\x02" + builder_key
    first_leaf = keccak256(b"\x00" + (0).to_bytes(8) + first)
    second_leaf = keccak256(b"\x00" + (1).to_bytes(8) + second)
    last_leaf = keccak256(b"\x00" + (2).to_bytes(8) + last)
    left = keccak256(b"\x01" + first_leaf + second_leaf)
    right = keccak256(b"\x01" + last_leaf + ZERO)
    root = keccak256(b"\x01" + left + right)

    install_system_registry(
        pre_state,
        REGISTRY,
        load_contract_bytecode(CONTRACTS, "system_registry.bin"),
        {},
    )
    tx_state = TransactionState(parent=block_env.state)
    set_code(
        tx_state,
        migrator,
        load_contract_bytecode(CONTRACTS, "registry_backfill.bin"),
    )
    for slot, value in enumerate(
        (int.from_bytes(REGISTRY, "big"), int.from_bytes(root, "big"), 3)
    ):
        set_storage(
            tx_state, migrator, Bytes32(slot.to_bytes(32)), U256(value)
        )
    incorporate_tx_into_block(tx_state, block_env.block_access_list_builder)

    authority_selector = keccak256(b"setAuthority(address,bool)")[:4]

    def authorize(writer: Address, allowed: bool) -> None:
        calldata = (
            authority_selector
            + writer.rjust(32, b"\0")
            + int(allowed).to_bytes(32)
        )
        process_checked_system_transaction(block_env, REGISTRY, calldata)

    def batch_call(entries: bytes, proof: tuple[Bytes32, ...]) -> bytes:
        selector = keccak256(b"migrate(bytes,bytes32[])")[:4]
        padded_entries = entries.ljust((len(entries) + 31) // 32 * 32, b"\0")
        entry_tail = len(entries).to_bytes(32) + padded_entries
        return (
            selector
            + (64).to_bytes(32)
            + (64 + len(entry_tail)).to_bytes(32)
            + entry_tail
            + len(proof).to_bytes(32)
            + b"".join(proof)
        )

    first_call = batch_call(first, (second_leaf, right))
    second_call = batch_call(second, (first_leaf, right))
    last_call = batch_call(last, (ZERO, left))
    with pytest.raises(InvalidBlock, match="call failed"):
        apply_registry_backfill_batch(block_env, migrator, first_call)

    authorize(migrator, True)
    cursor_slot = Bytes32((3).to_bytes(32))
    with pytest.raises(InvalidBlock, match="call failed"):
        apply_registry_backfill_batch(
            block_env, migrator, batch_call(first, (ZERO, right))
        )
    state = TransactionState(parent=block_env.state)
    assert get_storage(state, migrator, cursor_slot) == 0

    apply_registry_backfill_batch(block_env, migrator, first_call)
    state = TransactionState(parent=block_env.state)
    assert get_storage(state, migrator, cursor_slot) == 1
    with pytest.raises(InvalidBlock, match="call failed"):
        apply_registry_backfill_batch(block_env, migrator, first_call)

    apply_registry_backfill_batch(block_env, migrator, second_call)
    if malformed_final_batch:
        with pytest.raises(InvalidBlock, match="call failed"):
            apply_registry_backfill_batch(block_env, migrator, last_call)
        state = TransactionState(parent=block_env.state)
        assert get_storage(state, migrator, cursor_slot) == 2
        (builder_slot,) = deposit_registry_values((), (builder_key,))
        assert (
            get_storage(state, REGISTRY, keccak256(builder_slot + ZERO)) == 0
        )
        return

    apply_registry_backfill_batch(block_env, migrator, last_call)
    state = TransactionState(parent=block_env.state)
    assert get_storage(state, migrator, cursor_slot) == 3
    builder_keys = [*validator_keys, builder_key]
    for key in deposit_registry_values(validator_keys, builder_keys):
        registry_slot = keccak256(key + ZERO)
        assert get_storage(state, REGISTRY, registry_slot) == 1
    with pytest.raises(InvalidBlock, match="call failed"):
        apply_registry_backfill_batch(block_env, migrator, last_call)
    authorize(migrator, False)
