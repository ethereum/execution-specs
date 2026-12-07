"""Test fork-block detection from the chain's spec-fork transition."""

import pytest

from execution_testing import Address, Alloc, Environment, Hash
from execution_testing.client_clis.transition_tool import TransitionTool
from execution_testing.evm_tools.t8n import T8N, ForkCache
from execution_testing.forks import (
    BPO_SCENARIOS,
    AmsterdamToBogotaAtTime15k,
    Bogota,
    Fork,
    TransitionFork,
    transition_fork_from_to,
)
from execution_testing.specs import BlockchainTest

pytestmark = pytest.mark.evm_tools

ZERO_NONCE_STORAGE_ACCOUNTS = [Address(0x8253), Address(0x8254)]

BOGOTA_BPO_INCREASE = BPO_SCENARIOS[Bogota][0]
"""Bogota with a raised blob schedule: another fork, the same spec fork."""

BOGOTA_TO_BPO_INCREASE = transition_fork_from_to(Bogota, BOGOTA_BPO_INCREASE)
assert BOGOTA_TO_BPO_INCREASE is not None


@pytest.mark.parametrize(
    "test_fork,transition_timestamp",
    [
        pytest.param(Bogota, 0, id="no-transition"),
        pytest.param(AmsterdamToBogotaAtTime15k, 15_000, id="spec-fork"),
        pytest.param(BOGOTA_TO_BPO_INCREASE, 0, id="bpo"),
    ],
)
def test_fork_transition_timestamp(
    test_fork: Fork | TransitionFork,
    transition_timestamp: int,
) -> None:
    """
    Report a transition only when the chain switches spec forks.

    A transition into a BPO scenario of Bogota stays on the Bogota spec
    fork throughout, so the chain has no spec-fork transition.
    """
    test = BlockchainTest(fork=test_fork, pre=Alloc(), blocks=[], post={})
    assert test.fork_transition_timestamp() == transition_timestamp


def transition_tool_data(
    transition_timestamp: int, parent_timestamp: int, timestamp: int
) -> TransitionTool.TransitionToolData:
    """Return the data the filler hands to the t8n for one empty block."""
    return TransitionTool.TransitionToolData(
        alloc=Alloc(),
        txs=[],
        env=Environment(
            number=2,
            timestamp=timestamp,
            parent_timestamp=parent_timestamp,
            block_hashes={1: Hash(1)},
            base_fee_per_gas=7,
            parent_beacon_block_root=Hash(0),
            excess_blob_gas=0,
            prev_randao=Hash(0),
            slot_number=2,
        ),
        fork=Bogota,
        chain_id=1,
        reward=0,
        blob_schedule=None,
        fork_transition_timestamp=transition_timestamp,
        zero_nonce_storage_accounts=ZERO_NONCE_STORAGE_ACCOUNTS,
    )


@pytest.mark.parametrize(
    "transition_timestamp,parent_timestamp,timestamp,expect_bump",
    [
        pytest.param(15_000, 14_999, 15_000, True, id="at"),
        pytest.param(15_000, 14_999, 15_007, True, id="skipped-slot"),
        pytest.param(15_000, 15_000, 15_001, False, id="after"),
        pytest.param(0, 14_999, 15_000, False, id="no-transition"),
    ],
)
def test_fork_block_from_transition(
    transition_timestamp: int,
    parent_timestamp: int,
    timestamp: int,
    expect_bump: bool,
) -> None:
    """
    Apply the EIP-8253 bump only on the block the spec calls the fork block.

    External tools keep receiving the block's fork name and no transition.
    """
    data = transition_tool_data(
        transition_timestamp, parent_timestamp, timestamp
    )
    request = data.get_request_data().model_dump(
        mode="json", by_alias=True, exclude_none=True
    )
    assert request["state"]["fork"] == Bogota.transition_tool_name()

    with ForkCache() as cache:
        t8n = T8N(data, cache=cache)
        assert t8n.is_fork_block == expect_bump
        output = t8n.run().alloc.materialize()

    for address in ZERO_NONCE_STORAGE_ACCOUNTS:
        if expect_bump:
            account = output[address]
            assert account is not None
            assert account.nonce == 1
        else:
            assert address not in output


def test_fork_block_with_empty_list() -> None:
    """Leave the fork block untouched when the chain lists no accounts."""
    data = transition_tool_data(15_000, 14_999, 15_000)
    data.zero_nonce_storage_accounts = []
    with ForkCache() as cache:
        t8n = T8N(data, cache=cache)
        assert t8n.is_fork_block
        output = t8n.run().alloc.materialize()
    for address in ZERO_NONCE_STORAGE_ACCOUNTS:
        assert address not in output
