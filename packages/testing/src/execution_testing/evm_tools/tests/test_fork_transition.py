"""Test fork-block activation derived from the transition schedule."""

import argparse
import json
from io import StringIO
from typing import Literal

import pytest

from execution_testing import Address, Alloc, Environment, Hash
from execution_testing.client_clis.transition_tool import TransitionTool
from execution_testing.evm_tools.t8n import T8N, ForkCache
from execution_testing.evm_tools.t8n.cli import (
    build_t8n_from_cli_options,
    t8n_arguments,
)
from execution_testing.forks import (
    BPO_SCENARIOS,
    Amsterdam,
    AmsterdamToBogotaAtTime15k,
    Bogota,
    Fork,
    TransitionFork,
    transition_fork_from_to,
)

pytestmark = pytest.mark.evm_tools

ZERO_NONCE_STORAGE_ACCOUNTS = [Address(0x8253), Address(0x8254)]

BOGOTA_BPO_INCREASE = BPO_SCENARIOS[Bogota][0]
"""Bogota with a raised blob schedule: another fork, the same spec fork."""

BOGOTA_TO_BPO_INCREASE = transition_fork_from_to(Bogota, BOGOTA_BPO_INCREASE)
assert BOGOTA_TO_BPO_INCREASE is not None


def transition_tool_data(
    fork: Fork | TransitionFork, parent_timestamp: int, timestamp: int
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
        fork=fork,
        chain_id=1,
        reward=0,
        blob_schedule=None,
        zero_nonce_storage_accounts=ZERO_NONCE_STORAGE_ACCOUNTS,
    )


@pytest.mark.parametrize("path", ["in-process", "cli"])
@pytest.mark.parametrize(
    "fork,parent_timestamp,timestamp,active_fork,expect_bump",
    [
        pytest.param(
            AmsterdamToBogotaAtTime15k,
            14998,
            14999,
            Amsterdam,
            False,
            id="before",
        ),
        pytest.param(
            AmsterdamToBogotaAtTime15k, 14999, 15000, Bogota, True, id="at"
        ),
        pytest.param(
            AmsterdamToBogotaAtTime15k,
            14999,
            15007,
            Bogota,
            True,
            id="skipped-slot",
        ),
        pytest.param(
            AmsterdamToBogotaAtTime15k,
            15000,
            15001,
            Bogota,
            False,
            id="after",
        ),
        pytest.param(Bogota, 14999, 15000, Bogota, False, id="no-schedule"),
        pytest.param(
            BOGOTA_TO_BPO_INCREASE,
            14999,
            15000,
            BOGOTA_BPO_INCREASE,
            False,
            id="bpo-boundary",
        ),
    ],
)
def test_fork_block_from_schedule(
    fork: Fork | TransitionFork,
    parent_timestamp: int,
    timestamp: int,
    active_fork: Fork,
    expect_bump: bool,
    path: Literal["in-process", "cli"],
) -> None:
    """
    Apply the EIP-8253 bump only on the block that crosses the boundary.

    Only a boundary between two spec forks counts: a block that crosses
    into a BPO scenario of Bogota stays on the Bogota spec fork, so it is
    not a fork block.

    External tools keep receiving the resolved per-block fork name and no
    activation flag; the EELS t8n derives activation from the schedule,
    both in-process and through the CLI given the transition name.
    """
    data = transition_tool_data(fork, parent_timestamp, timestamp)
    request = data.get_request_data().model_dump(
        mode="json", by_alias=True, exclude_none=True
    )
    assert request["state"]["fork"] == active_fork.transition_tool_name()
    assert "forkActivation" not in request["state"]

    with ForkCache() as cache:
        if path == "in-process":
            t8n = T8N(data, cache=cache)
        else:
            parser = argparse.ArgumentParser()
            t8n_arguments(parser.add_subparsers())
            options = parser.parse_args(
                [
                    "t8n",
                    f"--state.fork={fork.name()}",
                    "--input.alloc=stdin",
                    "--input.env=stdin",
                    "--input.txs=stdin",
                ]
            )
            t8n = build_t8n_from_cli_options(
                options, StringIO(json.dumps(request["input"])), cache=cache
            )
        assert t8n.is_fork_block == expect_bump
        output = t8n.run().alloc.materialize()

    for address in ZERO_NONCE_STORAGE_ACCOUNTS:
        if expect_bump and path == "in-process":
            account = output[address]
            assert account is not None
            assert account.nonce == 1
        else:
            assert address not in output


def test_fork_block_with_empty_list() -> None:
    """Leave the fork block untouched when the chain lists no accounts."""
    data = transition_tool_data(AmsterdamToBogotaAtTime15k, 14999, 15000)
    data.zero_nonce_storage_accounts = []
    with ForkCache() as cache:
        t8n = T8N(data, cache=cache)
        assert t8n.is_fork_block
        output = t8n.run().alloc.materialize()
    for address in ZERO_NONCE_STORAGE_ACCOUNTS:
        assert address not in output
