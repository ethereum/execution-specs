"""Tests for pre-allocation group building."""

import json
from pathlib import Path
from typing import Dict

import ethereum.state as spec_state
import pytest
from ethereum_types.bytes import Bytes20
from ethereum_types.numeric import U256, Uint

from execution_testing.base_types import Address, StateCommitment
from execution_testing.fixtures.blockchain import FixtureHeader
from execution_testing.fixtures.pre_alloc_groups import (
    GroupPreAlloc,
    PreAllocGroupBuilder,
    merge_partial_group_files,
)
from execution_testing.forks import get_forks
from execution_testing.test_types import (
    Account,
    Alloc,
    Environment,
)


def test_builder_genesis_carries_the_environment() -> None:
    """
    Every `Environment` field the genesis header shares reaches that header.

    A final `PreAllocGroup` does not carry the `Environment` it was grouped
    on, only the `genesis` header the builder derives from it, so this
    mapping is the whole of what a consumer ends up seeing.

    The fields to compare come from the two models, so one added to both is
    covered without touching this test. Fields left `None` are skipped, and
    the newest fork is used: `FixtureHeader.genesis` dumps the environment
    with `exclude_none=True` and derives the rest itself, gated on the fork
    (the empty block access list hash, for one).
    """
    fork = get_forks()[-1]
    environment = Environment(
        fee_recipient=0x1234,
        prev_randao=0x5678,
        extra_data=b"\x01\x02",
        number=0,
        timestamp=7,
        difficulty=0,
        gas_limit=0x123456,
        base_fee_per_gas=99,
        excess_blob_gas=0x20000,
        blob_gas_used=0x10000,
        parent_beacon_block_root=0xABC,
        slot_number=42,
    ).set_fork_requirements(fork)

    genesis = (
        PreAllocGroupBuilder(
            test_ids=["tests/a.py::test_a"],
            environment=environment,
            fork=fork,
            pre=Alloc(),
        )
        .build()
        .genesis
    )

    carried = sorted(
        field
        for field in set(Environment.model_fields)
        & set(FixtureHeader.model_fields)
        if getattr(environment, field) is not None
    )
    assert carried, "no environment field reaches the genesis header"
    for field in carried:
        assert getattr(genesis, field) == getattr(environment, field), (
            f"{field} did not reach the genesis header: "
            f"{getattr(environment, field)} != {getattr(genesis, field)}"
        )


def test_structural_copy_drops_group_caches() -> None:
    """
    A copy that executes blocks reports its own state root and dump, not the
    group's cached genesis ones.
    """
    address = Address(0x1234)
    group = GroupPreAlloc.model_validate({address: Account(balance=1)})
    group.migrate_state_commitment(StateCommitment.MPT)
    genesis_root = group.state_root()
    genesis_dump = group.model_dump(mode="json")
    group._cached_state_root = genesis_root

    copied = group.structural_copy()
    diff = spec_state.BlockDiff(
        account_changes={
            Bytes20(address): spec_state.Account(
                nonce=Uint(1),
                balance=U256(2),
                code_hash=spec_state.EMPTY_CODE_HASH,
            )
        }
    )
    copied.compute_state_root(diff)
    copied.apply_diff(diff)

    expected = Alloc.model_validate({address: Account(nonce=1, balance=2)})
    expected.migrate_state_commitment(StateCommitment.MPT)
    assert copied.state_root() == expected.state_root() != genesis_root
    assert copied.model_dump(mode="json") != genesis_dump
    assert group.state_root() == genesis_root
    assert group.model_dump(mode="json") == genesis_dump


def test_merged_group_test_ids_are_sorted(tmp_path: Path) -> None:
    """
    A merged group lists its tests in sorted order, whichever worker filled
    them, so two fills of the same tests write the same group file.
    """
    fork = get_forks()[-1]
    group_file = tmp_path / "0x01.json"
    for worker_id, test_ids, address in [
        ("gw0", ["tests/b.py::test_b"], 0x2000),
        ("gw1", ["tests/c.py::test_c", "tests/a.py::test_a"], 0x1000),
    ]:
        PreAllocGroupBuilder(
            test_ids=test_ids,
            environment=Environment().set_fork_requirements(fork),
            fork=fork,
            group_hash=1,
            pre=Alloc({Address(address): Account(balance=1)}),
        ).to_partial_file(group_file, worker_id=worker_id)

    merge_partial_group_files(tmp_path)

    assert json.loads(group_file.read_text())["testIds"] == [
        "tests/a.py::test_a",
        "tests/b.py::test_b",
        "tests/c.py::test_c",
    ]


def _builder(pre: Alloc) -> PreAllocGroupBuilder:
    """Return a group builder seeded with `pre` as its first test's pre."""
    fork = get_forks()[-1]
    return PreAllocGroupBuilder(
        test_ids=["tests/a.py::test_a"],
        environment=Environment().set_fork_requirements(fork),
        fork=fork,
        pre=pre,
    )


def _add(
    builder: PreAllocGroupBuilder,
    test_id: str,
    accounts: Dict[Address, Account | None],
) -> None:
    """Add a test whose pre holds `accounts`, as the fill would."""
    pre = Alloc(accounts)
    pre.migrate_state_commitment(builder.pre.state_commitment())
    builder.add_test_alloc(test_id, pre)


def test_group_merge_adds_the_new_tests_accounts() -> None:
    """Adding a test keeps the group's accounts and adds the test's own."""
    builder = _builder(Alloc({Address(0x1000): Account(balance=1)}))

    _add(builder, "tests/b.py::test_b", {Address(0x2000): Account(balance=2)})

    assert builder.pre.root == {
        Address(0x1000): Account(balance=1),
        Address(0x2000): Account(balance=2),
    }
    assert builder.test_ids == ["tests/a.py::test_a", "tests/b.py::test_b"]


def test_group_merge_accepts_an_identical_account() -> None:
    """Two tests may share an address when they give it the same account."""
    builder = _builder(Alloc({Address(0x1000): Account(balance=1)}))

    _add(builder, "tests/b.py::test_b", {Address(0x1000): Account(balance=1)})

    assert builder.pre.root == {Address(0x1000): Account(balance=1)}


def test_group_merge_rejects_a_different_account_and_changes_nothing() -> None:
    """
    A different account at an address the group holds raises, and leaves
    the group as it was, accounts added by the same test included.
    """
    builder = _builder(Alloc({Address(0x1000): Account(balance=1)}))

    with pytest.raises(Alloc.CollisionError):
        _add(
            builder,
            "tests/b.py::test_b",
            {
                Address(0x0500): Account(balance=5),
                Address(0x1000): Account(balance=2),
            },
        )

    assert builder.pre.root == {Address(0x1000): Account(balance=1)}
    assert builder.test_ids == ["tests/a.py::test_a"]


def test_group_merge_drops_an_empty_account_two_tests_share() -> None:
    """
    An empty account two tests both declare leaves the group, while one
    only the first test declares stays.

    Pins current behavior: `Account.merge` of two empty accounts is empty,
    and the merge drops empty results.
    """
    builder = _builder(
        Alloc({Address(0x1000): Account(), Address(0x3000): Account()})
    )

    _add(builder, "tests/b.py::test_b", {Address(0x1000): Account()})

    assert builder.pre.root == {Address(0x3000): Account()}


def test_group_merge_skips_a_new_empty_account() -> None:
    """An empty account the group lacks is not added."""
    builder = _builder(Alloc({Address(0x1000): Account(balance=1)}))

    _add(builder, "tests/b.py::test_b", {Address(0x2000): Account()})

    assert builder.pre.root == {Address(0x1000): Account(balance=1)}
