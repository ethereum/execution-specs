"""Check the draft deposit allocation and system call framing."""

import pytest
from ethereum_types.bytes import Bytes32
from ethereum_types.numeric import U64, U256, Uint
from execution_testing import Op
from execution_testing.forks.bytecode import load_contract_bytecode

from ethereum.exceptions import InvalidBlock
from ethereum.forks.bogota.block_access_lists import BlockAccessListBuilder
from ethereum.forks.bogota.deposits import (
    install_deposit_contract,
    reset_deposit_counters,
    set_deposit_inhibited,
)
from ethereum.forks.bogota.fork import (
    SYSTEM_ADDRESS,
    process_checked_system_transaction,
)
from ethereum.forks.bogota.state_tracker import (
    BlockState,
    TransactionState,
    get_account,
    get_code,
    get_storage,
    incorporate_tx_into_block,
    set_storage,
)
from ethereum.forks.bogota.vm import BlockEnvironment
from ethereum.state import Address
from ethereum.state_mpt import State

DEPOSIT = Address(bytes.fromhex("00" * 18 + "8394"))
ZERO = Bytes32(bytes(32))


@pytest.fixture
def block_env() -> BlockEnvironment:
    """Start an empty block with the default system call access index."""
    return BlockEnvironment(
        chain_id=U64(1),
        state=BlockState(State()),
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


@pytest.mark.parametrize("variant", ["registry", "stateless"])
@pytest.mark.parametrize("inhibited", [False, True])
def test_sys_asm_deposit_admission_and_reset(
    block_env: BlockEnvironment, variant: str, inhibited: bool
) -> None:
    """Reset each role's count while preserving the admission flag."""
    runtime = load_contract_bytecode(
        "execution_testing.forks.forks.eips.bogota.eip_8483",
        f"eip8394_deposit_{variant}.bin",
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
