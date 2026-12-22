"""
Tests for the `KECCAKF1600` instruction of
[EIP-8563: Keccak-f[1600] Permutation Opcode](https://eips.ethereum.org/EIPS/eip-8563).

`KECCAKF1600` pops a memory offset and applies the Keccak-f[1600]
permutation in place to the 200 bytes there, for a flat fee and the cost of
expanding memory to hold them.
"""

import pytest
from execution_testing import (
    Account,
    Alloc,
    Fork,
    Op,
    StateTestFiller,
    Storage,
    Transaction,
    keccak256,
)

from .helpers import (
    COUNTING,
    EMPTY_BLOCK,
    EMPTY_BLOCK_SIZE,
    LAST_BIT,
    LOAD_CALLDATA,
    ONES,
    ZERO,
    Vector,
    expanded_memory_size,
    store_memory,
)
from .spec import Spec, ref_spec_8563

REFERENCE_SPEC_GIT_PATH = ref_spec_8563.git_path
REFERENCE_SPEC_VERSION = ref_spec_8563.version

pytestmark = pytest.mark.valid_from("EIP8563")

assert bytes(Op.KECCAKF1600) == bytes([Spec.KECCAKF1600_OPCODE]), (
    "the framework assembles KECCAKF1600 under another number than the EIP's"
)


@pytest.mark.parametrize(
    "vector",
    [
        pytest.param(ZERO, id="zero"),
        pytest.param(EMPTY_BLOCK, id="empty_sha3_256_block"),
        pytest.param(COUNTING, id="counting"),
        pytest.param(ONES, id="ones"),
        pytest.param(LAST_BIT, id="last_bit"),
    ],
)
def test_permutation(
    state_test: StateTestFiller,
    pre: Alloc,
    vector: Vector,
) -> None:
    """Test the permutation of a whole state."""
    storage = Storage()
    contract = pre.deploy_contract(
        LOAD_CALLDATA
        + Op.KECCAKF1600(0)
        + store_memory(storage, vector.permuted),
        storage=storage.canary(),
    )

    tx = Transaction(to=contract, data=vector.state, sender=pre.fund_eoa())

    state_test(pre=pre, post={contract: Account(storage=storage)}, tx=tx)


@pytest.mark.parametrize(
    "vector,written,trailing",
    [
        # Memory already holds the state, and more behind it.
        pytest.param(COUNTING, Spec.STATE_SIZE, 100, id="inside_memory"),
        # Memory ends within the state, whose rest reads as zeros.
        pytest.param(EMPTY_BLOCK, EMPTY_BLOCK_SIZE, 0, id="across_memory_end"),
    ],
)
@pytest.mark.parametrize("offset", [0, 1, 7, 8, 24, 25, 31, 32, 33, 1000])
def test_memory_in_place(
    state_test: StateTestFiller,
    pre: Alloc,
    vector: Vector,
    written: int,
    trailing: int,
    offset: int,
) -> None:
    """
    Test that the permutation replaces the state at any byte offset, keeps
    every other byte of memory, and expands memory to whole words.
    """
    before = b"\xff" * offset + vector.state[:written] + b"\xff" * trailing
    memory_size = expanded_memory_size(offset, 32 * -(-len(before) // 32))
    memory = bytearray(before.ljust(memory_size, b"\x00"))
    memory[offset : offset + Spec.STATE_SIZE] = vector.permuted

    storage = Storage()
    contract = pre.deploy_contract(
        LOAD_CALLDATA
        + Op.KECCAKF1600(offset)
        + Op.SSTORE(storage.store_next(memory_size, "msize"), Op.MSIZE)
        + Op.SSTORE(
            storage.store_next(keccak256(bytes(memory)), "memory_hash"),
            Op.SHA3(0, Op.MSIZE),
        ),
        storage=storage.canary(),
    )

    tx = Transaction(to=contract, data=before, sender=pre.fund_eoa())

    state_test(pre=pre, post={contract: Account(storage=storage)}, tx=tx)


@pytest.mark.parametrize(
    "gas_delta",
    [
        pytest.param(0, id="exact_gas"),
        pytest.param(-1, id="one_gas_short"),
    ],
)
@pytest.mark.parametrize(
    "offset,memory_size",
    [
        pytest.param(0, 0, id="empty_memory"),
        pytest.param(24, 0, id="ends_at_word_boundary"),
        pytest.param(25, 0, id="ends_past_word_boundary"),
        pytest.param(0, 160, id="partial_expansion"),
        pytest.param(0, 224, id="no_expansion"),
        pytest.param(24, 224, id="no_expansion_last_offset"),
        pytest.param(25, 224, id="one_word_expansion"),
        # The first word whose expansion has a quadratic cost.
        pytest.param(505, 704, id="quadratic_expansion"),
        pytest.param(100_000, 0, id="large_offset"),
    ],
)
def test_gas(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    offset: int,
    memory_size: int,
    gas_delta: int,
) -> None:
    """
    Test that `KECCAKF1600` costs `KECCAKF1600_GAS` and the expansion of
    memory, and halts with one gas less.
    """
    setup = Op.PUSH3(offset)
    if memory_size:
        setup = (
            Op.MSTORE8(memory_size - 1, 0, new_memory_size=memory_size) + setup
        )
    expansion_gas = fork.memory_expansion_gas_calculator()(
        new_bytes=expanded_memory_size(offset, memory_size),
        previous_bytes=memory_size,
    )
    call_gas = setup.gas_cost(fork) + Spec.KECCAKF1600_GAS + expansion_gas

    storage = Storage()
    callee = pre.deploy_contract(setup + Op.KECCAKF1600 + Op.STOP)
    caller = pre.deploy_contract(
        Op.SSTORE(
            storage.store_next(gas_delta == 0, "call_success"),
            Op.CALL(gas=call_gas + gas_delta, address=callee),
        ),
        storage=storage.canary(),
    )

    tx = Transaction(to=caller, sender=pre.fund_eoa())

    state_test(pre=pre, post={caller: Account(storage=storage)}, tx=tx)


@pytest.mark.parametrize(
    "offset",
    [
        pytest.param(2**32 - Spec.STATE_SIZE, id="end_at_2_32"),
        pytest.param(2**32, id="start_at_2_32"),
        pytest.param(2**64 - Spec.STATE_SIZE, id="end_at_2_64"),
        pytest.param(2**64, id="start_at_2_64"),
        # Rounding the end up to a whole word overflows, the end does not.
        pytest.param(2**256 - 231, id="rounded_end_at_2_256"),
        pytest.param(2**256 - Spec.STATE_SIZE, id="end_at_2_256"),
        pytest.param(2**256 - 1, id="max_offset"),
    ],
)
def test_offset_out_of_bounds(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    offset: int,
) -> None:
    """
    Test that `KECCAKF1600` runs out of gas at an offset no memory reaches,
    given enough gas for the offset that a truncation would leave.
    """
    call_gas = 2 * Op.KECCAKF1600(
        0, new_memory_size=expanded_memory_size(0)
    ).gas_cost(fork)

    storage = Storage()
    callee = pre.deploy_contract(Op.KECCAKF1600(offset) + Op.STOP)
    caller = pre.deploy_contract(
        Op.SSTORE(
            storage.store_next(0, "call_success"),
            Op.CALL(gas=call_gas, address=callee),
        ),
        storage=storage.canary(),
    )

    tx = Transaction(to=caller, sender=pre.fund_eoa())

    state_test(pre=pre, post={caller: Account(storage=storage)}, tx=tx)


def test_stack_underflow(
    state_test: StateTestFiller,
    pre: Alloc,
) -> None:
    """Test that `KECCAKF1600` halts on an empty stack."""
    storage = Storage()
    callee = pre.deploy_contract(Op.KECCAKF1600 + Op.STOP)
    caller = pre.deploy_contract(
        Op.SSTORE(
            storage.store_next(0, "call_success"),
            Op.CALL(gas=Op.GAS, address=callee),
        ),
        storage=storage.canary(),
    )

    tx = Transaction(to=caller, sender=pre.fund_eoa())

    state_test(pre=pre, post={caller: Account(storage=storage)}, tx=tx)


def test_stack_items(
    state_test: StateTestFiller,
    pre: Alloc,
) -> None:
    """Test that `KECCAKF1600` pops the offset alone and pushes nothing."""
    marker = 0xBEEF

    storage = Storage()
    contract = pre.deploy_contract(
        Op.PUSH2(marker)
        + Op.KECCAKF1600(0)
        # Store what is now on top of the stack.
        + Op.PUSH1(storage.store_next(marker, "top_of_stack"))
        + Op.SSTORE,
        storage=storage.canary(),
    )

    tx = Transaction(to=contract, sender=pre.fund_eoa())

    state_test(pre=pre, post={contract: Account(storage=storage)}, tx=tx)


@pytest.mark.with_all_call_opcodes
def test_call_contexts(
    state_test: StateTestFiller,
    pre: Alloc,
    call_opcode: Op,
) -> None:
    """
    Test that `KECCAKF1600` runs under every call opcode, a static call
    included, and permutes the memory of its own frame alone.
    """
    size = Spec.STATE_SIZE
    callee = pre.deploy_contract(
        LOAD_CALLDATA + Op.KECCAKF1600(0) + Op.RETURN(0, size)
    )

    storage = Storage()
    caller = pre.deploy_contract(
        LOAD_CALLDATA
        + Op.SSTORE(
            storage.store_next(1, "call_success"),
            call_opcode(
                address=callee, args_size=size, ret_offset=size, ret_size=size
            ),
        )
        + Op.SSTORE(
            storage.store_next(keccak256(COUNTING.state), "caller_memory"),
            Op.SHA3(0, size),
        )
        + Op.SSTORE(
            storage.store_next(keccak256(COUNTING.permuted), "returned"),
            Op.SHA3(size, size),
        ),
        storage=storage.canary(),
    )

    tx = Transaction(to=caller, data=COUNTING.state, sender=pre.fund_eoa())

    state_test(pre=pre, post={caller: Account(storage=storage)}, tx=tx)
