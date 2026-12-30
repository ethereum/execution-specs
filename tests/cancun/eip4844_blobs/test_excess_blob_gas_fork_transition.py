"""
Test `excessBlobGas` & `blobGasUsed` block fields at fork transition.

Tests for [EIP-4844: Shard Blob Transactions](https://eips.ethereum.org/EIPS/eip-4844).
"""

from typing import List, Mapping

import pytest
from execution_testing import (
    EOA,
    Account,
    Address,
    Alloc,
    Block,
    BlockchainTestFiller,
    BlockException,
    EngineAPIError,
    Environment,
    Fork,
    Hash,
    Header,
    Op,
    ParameterSet,
    RecipientType,
    Transaction,
    TransactionException,
    TransitionFork,
    add_kzg_version,
)

from .spec import Spec, SpecHelpers, ref_spec_4844

REFERENCE_SPEC_GIT_PATH = ref_spec_4844.git_path
REFERENCE_SPEC_VERSION = ref_spec_4844.version

# Timestamp of the fork
FORK_TIMESTAMP = 15_000
PRE_FORK_BLOCK_TIMESTAMPS = range(999, FORK_TIMESTAMP, 1_000)

# Non-zero to avoid account creation charges
DESTINATION_ACCOUNT_START_BALANCE = 1


def get_pre_fork_excess_blob_gas(
    pre_fork: Fork,
    pre_fork_blobs_per_block: int,
    block_base_fee_per_gas: int,
) -> int:
    """
    Return the excess blob gas of the last pre-fork block.

    Uses the pre-fork calculator, which handles the EIP-7918 reserve price
    for >=Osaka.
    """
    if not pre_fork.supports_blobs():
        return 0

    calc_excess_blob_gas = pre_fork.excess_blob_gas_calculator()
    excess_blob_gas = 0

    # First block is built on genesis which has 0 blobs
    for i in range(len(PRE_FORK_BLOCK_TIMESTAMPS)):
        parent_blob_count = 0 if i == 0 else pre_fork_blobs_per_block
        excess_blob_gas = calc_excess_blob_gas(
            parent_excess_blob_gas=excess_blob_gas,
            parent_blob_count=parent_blob_count,
            parent_base_fee_per_gas=block_base_fee_per_gas,
        )

    return excess_blob_gas


def get_fork_block_reserve_price_base_fee(
    pre_fork: Fork,
    post_fork: Fork,
    pre_fork_blobs_per_block: int,
    delta: int,
) -> int:
    """
    Return the base fee that sits `delta` above the EIP-7918 reserve price
    boundary of the fork block.

    The boundary depends on the blob base fee at the fork, which in turn
    depends on the base fee through the pre-fork reserve price, so iterate
    until the value is stable.
    """
    base_fee = 1
    for _ in range(10):
        parent_excess_blob_gas = get_pre_fork_excess_blob_gas(
            pre_fork, pre_fork_blobs_per_block, base_fee
        )
        next_base_fee = (
            SpecHelpers.get_reserve_price_boundary_base_fee(
                fork=post_fork,
                parent_excess_blob_gas=parent_excess_blob_gas,
            )
            + delta
        )
        if next_base_fee == base_fee:
            return base_fee
        base_fee = next_base_fee
    raise AssertionError(
        "Reserve price base fee did not converge for "
        f"{pre_fork.name()} to {post_fork.name()}"
    )


def reserve_price_cases(fork: TransitionFork) -> List[ParameterSet]:
    """
    Return the base fee cases to cover at the fork block.

    The boundary cases only apply when the fork introduces or keeps the
    EIP-7918 reserve price.
    """
    cases = ["reserve_inactive"]
    if fork.transitions_to().blob_reserve_price_active():
        cases += ["reserve_boundary", "reserve_active"]
    return [pytest.param(case, id=case) for case in cases]


@pytest.fixture
def pre_fork(fork: TransitionFork) -> Fork:
    """Fork from which the transition starts."""
    return fork.transitions_from()


@pytest.fixture
def post_fork(fork: TransitionFork) -> Fork:
    """Fork at which the transition ends."""
    return fork.transitions_to()


@pytest.fixture
def block_gas_limit(pre_fork: Fork) -> int:  # noqa: D103
    gas_limit = int(Environment().gas_limit)
    tx_gas_limit_cap = pre_fork.transaction_gas_limit_cap()
    if tx_gas_limit_cap is not None:
        # Below transaction gas limit cap to reach gas limit easily
        gas_limit = min(gas_limit, tx_gas_limit_cap * 2)
    return gas_limit


@pytest.fixture
def genesis_environment(
    block_gas_limit: int, block_base_fee_per_gas: int, pre_fork: Fork
) -> Environment:
    """
    Genesis environment that enables existing transition tests to be used of
    BPO forks. Compatible with all fork transitions.
    """
    return Environment(
        base_fee_per_gas=(
            block_base_fee_per_gas * pre_fork.base_fee_max_change_denominator()
        )
        // 7,
        gas_limit=block_gas_limit,
    )


@pytest.fixture
def pre_fork_blobs_per_block(pre_fork: Fork) -> int:
    """Amount of blobs to produce with the pre-fork rules."""
    if pre_fork.supports_blobs():
        return pre_fork.max_blobs_per_block()
    return 0


@pytest.fixture
def post_fork_blobs_per_block(post_fork: Fork) -> int:
    """Amount of blobs to produce with the post-fork rules."""
    return post_fork.target_blobs_per_block() + 1


@pytest.fixture
def pre_fork_blocks(
    pre_fork_blobs_per_block: int,
    destination_account: Address,
    gas_spender_account: Address,
    sender: EOA,
    pre_fork: Fork,
    block_base_fee_per_gas: int,
    block_gas_limit: int,
) -> List[Block]:
    """Generate blocks to reach the fork."""
    blocks = []

    for t in PRE_FORK_BLOCK_TIMESTAMPS:
        remaining_gas = block_gas_limit // 2
        if pre_fork_blobs_per_block == 0:
            blocks.append(
                Block(
                    txs=[
                        Transaction(
                            to=gas_spender_account,
                            value=0,
                            gas_limit=remaining_gas,
                            max_fee_per_gas=1_000_000,
                            max_priority_fee_per_gas=10,
                            sender=sender,
                        )
                    ],
                    timestamp=t,
                )
            )
            continue

        # Split into multi txs for forks where max per tx < max per block
        txs = []
        blob_index = 0
        remaining_blobs = pre_fork_blobs_per_block
        max_blobs_per_tx = pre_fork.max_blobs_per_tx()

        while remaining_blobs > 0:
            tx_blobs = min(remaining_blobs, max_blobs_per_tx)
            blob_tx_gas_limit = (
                pre_fork.transaction_intrinsic_cost_calculator()(
                    sends_value=True, recipient_type=RecipientType.EOA
                )
            )
            txs.append(
                Transaction(
                    ty=Spec.BLOB_TX_TYPE,
                    to=destination_account,
                    value=1,
                    gas_limit=blob_tx_gas_limit,
                    max_fee_per_gas=1_000_000,
                    max_priority_fee_per_gas=10,
                    max_fee_per_blob_gas=100,
                    access_list=[],
                    blob_versioned_hashes=add_kzg_version(
                        [Hash(blob_index + x) for x in range(tx_blobs)],
                        Spec.BLOB_COMMITMENT_VERSION_KZG,
                    ),
                    sender=sender,
                )
            )
            remaining_gas -= blob_tx_gas_limit
            blob_index += tx_blobs
            remaining_blobs -= tx_blobs
        txs.append(
            Transaction(
                to=gas_spender_account,
                value=0,
                gas_limit=remaining_gas,
                max_fee_per_gas=1_000_000,
                max_priority_fee_per_gas=10,
                sender=sender,
            )
        )
        block = Block(
            txs=txs,
            timestamp=t,
            header_verify=Header(base_fee_per_gas=block_base_fee_per_gas),
        )
        blocks.append(block)
    return blocks


@pytest.fixture
def reserve_price_case() -> str:
    """Return the default base fee case for the fork block."""
    return "reserve_inactive"


@pytest.fixture
def block_base_fee_per_gas(
    block_base_fee_per_gas: int,
    pre_fork: Fork,
    post_fork: Fork,
    pre_fork_blobs_per_block: int,
    reserve_price_case: str,
) -> int:
    """
    Return the base fee per gas of the pre-fork blocks.

    Boundary cases are derived from the post-fork blob parameters so that
    the fork block always lands on the intended side of the EIP-7918 reserve
    price condition.
    """
    if reserve_price_case == "reserve_inactive":
        return block_base_fee_per_gas
    if reserve_price_case == "reserve_boundary":
        delta = 0
    elif reserve_price_case == "reserve_active":
        delta = 1
    else:
        raise ValueError(f"unhandled reserve price case {reserve_price_case}")
    return get_fork_block_reserve_price_base_fee(
        pre_fork, post_fork, pre_fork_blobs_per_block, delta
    )


@pytest.fixture
def pre_fork_excess_blob_gas(
    pre_fork: Fork,
    pre_fork_blobs_per_block: int,
    block_base_fee_per_gas: int,
) -> int:
    """Return the cumulative excess blob gas up until the fork."""
    return get_pre_fork_excess_blob_gas(
        pre_fork, pre_fork_blobs_per_block, block_base_fee_per_gas
    )


@pytest.fixture
def post_fork_block_count(post_fork: Fork) -> int:
    """Amount of blocks to produce with the post-fork rules."""
    return SpecHelpers.get_min_excess_blobs_for_blob_gas_price(
        fork=post_fork, blob_gas_price=2
    ) // (post_fork.max_blobs_per_block() - post_fork.target_blobs_per_block())


@pytest.fixture
def destination_account(pre: Alloc) -> Address:  # noqa: D103
    # Non-empty account to receive the blobs
    return pre.fund_eoa(amount=DESTINATION_ACCOUNT_START_BALANCE)


@pytest.fixture
def gas_spender_account(pre: Alloc) -> Address:  # noqa: D103
    # Account that when called consumes the entirety of the transaction's gas
    return pre.deploy_contract(code=Op.INVALID)


@pytest.fixture
def fork_block_excess_blob_gas(
    post_fork: Fork,
    pre_fork_excess_blob_gas: int,
    pre_fork_blobs_per_block: int,
    block_base_fee_per_gas: int,
) -> int:
    """Calculate the expected excess blob gas for the fork block."""
    if pre_fork_blobs_per_block == 0:
        return 0
    calc_excess_blob_gas_post_fork = post_fork.excess_blob_gas_calculator()
    return calc_excess_blob_gas_post_fork(
        parent_excess_blob_gas=pre_fork_excess_blob_gas,
        parent_blob_count=pre_fork_blobs_per_block,
        parent_base_fee_per_gas=block_base_fee_per_gas,
    )


@pytest.fixture
def post_fork_blocks(
    destination_account: Address,
    post_fork_block_count: int,
    pre_fork_blobs_per_block: int,
    post_fork_blobs_per_block: int,
    fork_block_excess_blob_gas: int,
    sender: EOA,
    pre_fork_blocks: List[Block],
    post_fork: Fork,
) -> list[Block]:
    """Generate blocks after the fork."""
    blocks = []
    # The blob gas price keeps rising while the blocks hold more blobs than
    # the target, and jumps at the fork if the update fraction drops, so
    # cover the price the last block can reach.
    max_fee_per_blob_gas = max(
        100,
        post_fork.blob_gas_price_calculator()(
            excess_blob_gas=fork_block_excess_blob_gas
            + post_fork_block_count
            * (
                post_fork.max_blobs_per_block()
                - post_fork.target_blobs_per_block()
            )
            * post_fork.blob_gas_per_blob()
        ),
    )

    for i in range(post_fork_block_count):
        if post_fork_blobs_per_block == 0:
            if i == 0:
                blocks.append(
                    Block(
                        txs=[],
                        header_verify=Header(
                            excess_blob_gas=fork_block_excess_blob_gas,
                        ),
                    )
                )
            else:
                blocks.append(Block(txs=[]))
            continue

        # Split into multi txs for forks where max per tx < max per block
        txs = []
        blob_index = 0
        remaining_blobs = post_fork_blobs_per_block
        max_blobs_per_tx = post_fork.max_blobs_per_tx()
        while remaining_blobs > 0:
            tx_blobs = min(remaining_blobs, max_blobs_per_tx)
            txs.append(
                Transaction(
                    ty=Spec.BLOB_TX_TYPE,
                    to=destination_account,
                    value=1,
                    gas_limit=100_000,
                    max_fee_per_gas=1_000_000,
                    max_priority_fee_per_gas=10,
                    max_fee_per_blob_gas=max_fee_per_blob_gas,
                    blob_versioned_hashes=add_kzg_version(
                        [Hash(blob_index + x) for x in range(tx_blobs)],
                        Spec.BLOB_COMMITMENT_VERSION_KZG,
                    ),
                    sender=sender,
                )
            )
            blob_index += tx_blobs
            remaining_blobs -= tx_blobs

        if i == 0:
            blocks.append(
                Block(
                    txs=txs,
                    header_verify=Header(
                        excess_blob_gas=fork_block_excess_blob_gas,
                    ),
                )
            )
        else:
            blocks.append(Block(txs=txs))

    return blocks


@pytest.fixture
def post(  # noqa: D103
    pre_fork_blocks: List[Block],
    pre_fork_blobs_per_block: int,
    post_fork_block_count: int,
    post_fork_blobs_per_block: int,
    destination_account: Address,
    fork: TransitionFork,
) -> Mapping[Address, Account]:
    pre_fork_tx_count_per_block = 0
    if pre_fork_blobs_per_block > 0:
        max_blobs_per_tx_pre = fork.transitions_from().max_blobs_per_tx()
        pre_fork_tx_count_per_block = (
            pre_fork_blobs_per_block + max_blobs_per_tx_pre - 1
        ) // max_blobs_per_tx_pre

    post_fork_tx_count_per_block = 0
    if post_fork_blobs_per_block > 0:
        max_blobs_per_tx_post = fork.transitions_to().max_blobs_per_tx()
        post_fork_tx_count_per_block = (
            post_fork_blobs_per_block + max_blobs_per_tx_post - 1
        ) // max_blobs_per_tx_post

    pre_fork_value = len(pre_fork_blocks) * pre_fork_tx_count_per_block
    post_fork_value = post_fork_block_count * post_fork_tx_count_per_block
    total_value = pre_fork_value + post_fork_value

    if total_value == 0:
        return {}
    return {
        destination_account: Account(
            balance=total_value + DESTINATION_ACCOUNT_START_BALANCE
        ),
    }


@pytest.mark.valid_at_transition_to("Cancun", subsequent_forks=False)
@pytest.mark.parametrize(
    "excess_blob_gas_present,blob_gas_used_present",
    [
        (True, False),
        (False, True),
        (True, True),
    ],
)
@pytest.mark.exception_test
def test_invalid_pre_fork_block_with_blob_fields(
    blockchain_test: BlockchainTestFiller,
    genesis_environment: Environment,
    pre: Alloc,
    pre_fork_blocks: List[Block],
    excess_blob_gas_present: bool,
    blob_gas_used_present: bool,
) -> None:
    """
    Test block rejection when `excessBlobGas` and/or `blobGasUsed` fields are
    present on a pre-fork block.

    Blocks sent by NewPayloadV2 (Shanghai) that contain `excessBlobGas` and
    `blobGasUsed` fields must be rejected with the appropriate
    `EngineAPIError.InvalidParams` error.
    """
    header_modifier = Header(
        excess_blob_gas=0 if excess_blob_gas_present else None,
        blob_gas_used=0 if blob_gas_used_present else None,
    )
    blockchain_test(
        pre=pre,
        post={},
        blocks=pre_fork_blocks[:-1]
        + [
            Block(
                timestamp=(FORK_TIMESTAMP - 1),
                rlp_modifier=header_modifier,
                exception=BlockException.INCORRECT_BLOCK_FORMAT,
                engine_api_error_code=EngineAPIError.InvalidParams,
            )
        ],
        genesis_environment=genesis_environment,
    )


@pytest.mark.valid_at_transition_to("Cancun", subsequent_forks=False)
@pytest.mark.parametrize(
    "excess_blob_gas_missing,blob_gas_used_missing",
    [
        (True, False),
        (False, True),
        (True, True),
    ],
)
@pytest.mark.exception_test
def test_invalid_post_fork_block_without_blob_fields(
    blockchain_test: BlockchainTestFiller,
    genesis_environment: Environment,
    pre: Alloc,
    pre_fork_blocks: List[Block],
    excess_blob_gas_missing: bool,
    blob_gas_used_missing: bool,
) -> None:
    """
    Test block rejection when `excessBlobGas` and/or `blobGasUsed` fields are
    missing on a post-fork block.

    Blocks sent by NewPayloadV3 (Cancun) without `excessBlobGas` and
    `blobGasUsed` fields must be rejected with the appropriate
    `EngineAPIError.InvalidParams` error.
    """
    header_modifier = Header()
    if excess_blob_gas_missing:
        header_modifier.excess_blob_gas = Header.REMOVE_FIELD
    if blob_gas_used_missing:
        header_modifier.blob_gas_used = Header.REMOVE_FIELD
    blockchain_test(
        pre=pre,
        post={},
        blocks=pre_fork_blocks
        + [
            Block(
                timestamp=FORK_TIMESTAMP,
                rlp_modifier=header_modifier,
                exception=BlockException.INCORRECT_BLOCK_FORMAT,
                engine_api_error_code=EngineAPIError.InvalidParams,
            )
        ],
        genesis_environment=genesis_environment,
    )


@pytest.mark.valid_at_transition_to("Cancun", subsequent_forks=False)
@pytest.mark.parametrize_by_fork(
    "post_fork_block_count,post_fork_blobs_per_block",
    lambda fork: [
        pytest.param(
            SpecHelpers.get_min_excess_blobs_for_blob_gas_price(
                fork=fork.transitions_to(), blob_gas_price=2
            )
            // (
                fork.transitions_to().max_blobs_per_block()
                - fork.transitions_to().target_blobs_per_block()
            )
            + 2,
            fork.transitions_to().max_blobs_per_block(),
            id="max_blobs",
        ),
        pytest.param(10, 0, id="no_blobs"),
        pytest.param(
            10,
            fork.transitions_to().target_blobs_per_block(),
            id="target_blobs",
        ),
    ],
)
@pytest.mark.eels_base_coverage
def test_fork_transition_excess_blob_gas_at_blob_genesis(
    blockchain_test: BlockchainTestFiller,
    genesis_environment: Environment,
    pre: Alloc,
    pre_fork_blocks: List[Block],
    post_fork_blocks: List[Block],
    post: Mapping[Address, Account],
) -> None:
    """
    Test `excessBlobGas` calculation in the header when the fork is activated.

    Also produce enough blocks to test the blob gas price increase when the
    block is full with `SpecHelpers.max_blobs_per_block()` blobs.
    """
    blockchain_test(
        pre=pre,
        post=post,
        blocks=pre_fork_blocks + post_fork_blocks,
        genesis_environment=genesis_environment,
    )


@pytest.mark.valid_for_bpo_forks
@pytest.mark.valid_at_transition_to("Prague", subsequent_forks=True)
@pytest.mark.parametrize_by_fork(
    "post_fork_block_count,pre_fork_blobs_per_block,post_fork_blobs_per_block",
    lambda fork: [
        pytest.param(
            SpecHelpers.get_min_excess_blobs_for_blob_gas_price(
                fork=fork.transitions_from(), blob_gas_price=2
            )
            // (
                fork.transitions_to().max_blobs_per_block()
                - fork.transitions_to().target_blobs_per_block()
            )
            + 2,
            fork.transitions_from().max_blobs_per_block(),
            fork.transitions_to().max_blobs_per_block(),
            id="max_blobs_before_and_after",
        ),
        pytest.param(
            10,
            0,
            fork.transitions_to().max_blobs_per_block(),
            id="no_blobs_before_and_max_blobs_after",
        ),
        pytest.param(
            10,
            fork.transitions_from().max_blobs_per_block(),
            0,
            id="max_blobs_before_and_no_blobs_after",
        ),
        pytest.param(
            10,
            fork.transitions_from().target_blobs_per_block(),
            fork.transitions_to().target_blobs_per_block(),
            id="target_blobs_before_and_after",
        ),
        pytest.param(
            10,
            1,
            fork.transitions_to().max_blobs_per_block(),
            id="single_blob_before_and_max_blobs_after",
        ),
        pytest.param(
            10,
            fork.transitions_from().max_blobs_per_block(),
            1,
            id="max_blobs_before_and_single_blob_after",
        ),
    ],
)
@pytest.mark.parametrize_by_fork("reserve_price_case", reserve_price_cases)
def test_fork_transition_excess_blob_gas_post_blob_genesis(
    blockchain_test: BlockchainTestFiller,
    genesis_environment: Environment,
    pre: Alloc,
    pre_fork_blocks: List[Block],
    post_fork_blocks: List[Block],
    post: Mapping[Address, Account],
) -> None:
    """
    Test `excessBlobGas` calculation in the header when the fork is activated.
    """
    blockchain_test(
        pre=pre,
        post=post,
        blocks=pre_fork_blocks + post_fork_blocks,
        genesis_environment=genesis_environment,
    )


def max_blobs_before_the_fork(fork: TransitionFork) -> List[ParameterSet]:
    """
    Return the blobs per block before and after the fork, starting from
    blocks that leave the fork block's parent with blob gas.
    """
    before = fork.transitions_from()
    after = fork.transitions_to()
    # The spec takes a parent header from the fork module right before its
    # own, which a transition that skips unscheduled BPO forks is not.
    marks = [] if before.bpo_fork() else [pytest.mark.eels_base_coverage]
    return [
        pytest.param(
            before.max_blobs_per_block(),
            after.max_blobs_per_block(),
            id="max_blobs_before_and_after",
            marks=marks,
        ),
        pytest.param(
            before.max_blobs_per_block(),
            0,
            id="max_blobs_before_and_no_blobs_after",
            marks=marks,
        ),
    ]


@pytest.mark.valid_at_transition_to("Osaka", subsequent_forks=True)
@pytest.mark.parametrize("post_fork_block_count", [2])
@pytest.mark.parametrize_by_fork(
    "pre_fork_blobs_per_block,post_fork_blobs_per_block",
    max_blobs_before_the_fork,
)
@pytest.mark.parametrize_by_fork("reserve_price_case", reserve_price_cases)
def test_fork_transition_keeps_excess_blob_gas(
    blockchain_test: BlockchainTestFiller,
    genesis_environment: Environment,
    pre: Alloc,
    pre_fork_blocks: List[Block],
    post_fork_blocks: List[Block],
    fork_block_excess_blob_gas: int,
    post: Mapping[Address, Account],
) -> None:
    """
    Test that the fork block derives `excessBlobGas` from its parent when a
    named fork leaves the blob parameters unchanged.

    `test_fork_transition_excess_blob_gas_post_blob_genesis` only runs where
    the parameters change.
    """
    assert fork_block_excess_blob_gas > 0
    blockchain_test(
        pre=pre,
        post=post,
        blocks=pre_fork_blocks + post_fork_blocks,
        genesis_environment=genesis_environment,
    )


@pytest.mark.valid_for_bpo_forks
@pytest.mark.valid_at_transition_to("Prague", subsequent_forks=True)
@pytest.mark.exception_test
def test_fork_transition_blob_count_above_new_max(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
    pre_fork: Fork,
    post_fork: Fork,
    destination_account: Address,
) -> None:
    """
    Test a block above the new blob limit is rejected from the activation
    block, even when the old limit allowed it one block earlier.
    """
    blob_count = post_fork.max_blobs_per_block() + 1
    max_blobs_per_tx = min(
        pre_fork.max_blobs_per_tx(), post_fork.max_blobs_per_tx()
    )

    def blob_txs() -> List[Transaction]:
        sender = pre.fund_eoa()
        txs = []
        for first_blob in range(0, blob_count, max_blobs_per_tx):
            tx_blobs = min(max_blobs_per_tx, blob_count - first_blob)
            txs.append(
                Transaction(
                    ty=Spec.BLOB_TX_TYPE,
                    to=destination_account,
                    max_fee_per_blob_gas=100,
                    blob_versioned_hashes=add_kzg_version(
                        [Hash(first_blob + x) for x in range(tx_blobs)],
                        Spec.BLOB_COMMITMENT_VERSION_KZG,
                    ),
                    sender=sender,
                )
            )
        return txs

    blocks = []
    if blob_count <= pre_fork.max_blobs_per_block():
        blocks.append(Block(txs=blob_txs(), timestamp=FORK_TIMESTAMP - 1))
    # Only the last transaction crosses the new limit.
    error = TransactionException.TYPE_3_TX_MAX_BLOB_GAS_ALLOWANCE_EXCEEDED
    txs = blob_txs()
    txs[-1] = txs[-1].with_error(error)
    blocks.append(Block(txs=txs, timestamp=FORK_TIMESTAMP, exception=error))
    blockchain_test(pre=pre, post={}, blocks=blocks)
