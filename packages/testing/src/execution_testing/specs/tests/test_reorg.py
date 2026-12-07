"""Tests for the ``ReorgTest`` spec: DAG filling and fixture emission."""

from typing import Any, Callable, List, Tuple

import pytest
from pydantic import ValidationError

from execution_testing.base_types import Address, Hash
from execution_testing.client_clis import TransitionTool
from execution_testing.exceptions import BlockException, EngineAPIError
from execution_testing.fixtures import BlockchainEngineReorgFixture
from execution_testing.fixtures.blockchain import PayloadAttributes
from execution_testing.fixtures.reorg import (
    GENESIS_LABEL,
    AccountExpectation,
    AssertHeadStep,
    AssertReceiptStep,
    AssertStateStep,
    ForkchoiceUpdatedStep,
    GetPayloadStep,
    NewPayloadStep,
    Outcome,
    Step,
    TxRef,
)
from execution_testing.forks import (
    Amsterdam,
    BPO2ToAmsterdamAtTime15k,
    Cancun,
    Fork,
    Osaka,
    Prague,
    ShanghaiToCancunAtTime15k,
)
from execution_testing.test_types import (
    Account,
    Alloc,
    Environment,
    Tip,
    Transaction,
)

from ..blockchain import Header
from ..reorg import ReorgBlock, ReorgTest

SENDER = Address(0xA94F5374FCE5EDBC8E2A8697C15331677E6EBF0B)
RECIPIENT = Address(0xC0DE)


def pre_alloc() -> Alloc:
    """Funded sender."""
    return Alloc(
        {SENDER: Account(balance=10**21, nonce=0)}
    ).with_genesis_accounts()


def tx(nonce: int, value: int) -> Transaction:
    """Simple value transfer from the funded sender."""
    return Transaction(
        nonce=nonce,
        to=RECIPIENT,
        value=value,
        gas_limit=21_000,
        gas_price=10,
        secret_key=Hash(
            0x45A915E4D060149EB4365960E6A7A45F334393093061116B197E3240065FF2D8
        ),
    )


@pytest.mark.parametrize("fork", [Cancun, Prague])
def test_fill_sibling_and_invalid_child(
    fork: Fork, default_t8n: TransitionTool
) -> None:
    r"""
    Fill a DAG with a sibling block and a block built on an invalid parent.

    genesis <- a1 <- a2
                 \\- b2 (same height as a2, different tx)
                 \\- i2 (invalid state root) <- i3 (valid child of invalid)
    """
    test = ReorgTest(
        fork=fork,
        genesis_environment=Environment(),
        pre=pre_alloc(),
        blocks=[
            ReorgBlock(label="a1", txs=[tx(0, 1)]),
            ReorgBlock(label="a2", txs=[tx(1, 2)]),
            ReorgBlock(label="b2", parent="a1", txs=[tx(1, 3)]),
            ReorgBlock(
                label="i2",
                parent="a1",
                txs=[tx(1, 4)],
                rlp_modifier=Header(state_root=Hash(1)),
                exception=[
                    BlockException.INVALID_STATE_ROOT,
                    BlockException.INVALID_BLOCK_HASH,
                ],
            ),
            ReorgBlock(label="i3", parent="i2", txs=[tx(2, 5)]),
        ],
        steps=[
            NewPayloadStep(block="a1"),
            ForkchoiceUpdatedStep(head="a1"),
            NewPayloadStep(block="a2"),
            ForkchoiceUpdatedStep(head="a2"),
            NewPayloadStep(block="b2"),
            # i2 may be INVALID or, off the canonical chain, ACCEPTED; i3's
            # legal answers differ, so each outcome gets its own i3.
            NewPayloadStep(
                block="i2",
                branches={
                    "invalid": [NewPayloadStep(block="i3")],
                    "accepted": [NewPayloadStep(block="i3")],
                },
            ),
            # Last: nothing may follow its applied/refused divergence.
            ForkchoiceUpdatedStep(head="b2"),
        ],
    )
    fixture = test.generate(
        t8n=default_t8n, fixture_format=BlockchainEngineReorgFixture
    ).fixture
    assert isinstance(fixture, BlockchainEngineReorgFixture)

    blocks = fixture.blocks
    assert set(blocks) == {"a1", "a2", "b2", "i2", "i3"}
    p = {k: v.payload.params[0] for k, v in blocks.items()}

    # Parent links follow the labeled DAG, not list order.
    assert p["a2"].parent_hash == p["a1"].block_hash
    assert p["b2"].parent_hash == p["a1"].block_hash
    assert p["i2"].parent_hash == p["a1"].block_hash
    assert p["i3"].parent_hash == p["i2"].block_hash
    # Siblings occupy the same height with distinct hashes.
    assert p["a2"].number == p["b2"].number == 2
    assert p["a2"].block_hash != p["b2"].block_hash
    # Invalid block carries the corrupted state root; its child is built on
    # the correct post-state so its own header is internally consistent.
    assert p["i2"].state_root == Hash(1)
    assert p["i3"].state_root != Hash(1)
    # Stored payloads carry only the newPayload request.
    dumped_payload = fixture.json_dict_with_info()["blocks"]["i2"]["payload"]
    assert set(dumped_payload) == {"params", "newPayloadVersion"}
    # Only the invalid block says why it is invalid.
    dumped_blocks = fixture.json_dict_with_info()["blocks"]
    assert dumped_blocks["i2"]["validationError"] == (
        "BlockException.INVALID_STATE_ROOT|BlockException.INVALID_BLOCK_HASH"
    )
    assert "validationError" not in dumped_blocks["i3"]
    assert "validationError" not in dumped_blocks["a1"]
    # A payload with a wrong block hash says so.
    bad_hash = ReorgBlock(label="h", engine_new_payload_block_hash=Hash(1))
    assert ReorgTest._validation_error(bad_hash) == [
        BlockException.INVALID_BLOCK_HASH
    ]

    # Model annotations.
    steps = fixture.steps
    np_b2 = steps[4]
    assert isinstance(np_b2, NewPayloadStep)
    assert [o.id for o in np_b2.expect] == ["valid", "accepted"]
    np_i2 = steps[5]
    assert isinstance(np_i2, NewPayloadStep)
    assert [o.id for o in np_i2.expect] == ["invalid", "accepted"]
    assert np_i2.expect[0].latest_valid_hash == "a1"
    # Rejected or only received, i2 leaves i3 the same outcomes.
    for outcome_id in ("invalid", "accepted"):
        (np_i3,) = np_i2.branches[outcome_id]
        assert isinstance(np_i3, NewPayloadStep)
        assert [o.id for o in np_i3.expect] == [
            "invalid",
            "syncing",
            "accepted",
        ]
    fcu_b2 = steps[6]
    assert isinstance(fcu_b2, ForkchoiceUpdatedStep)
    assert [o.id for o in fcu_b2.expect] == ["applied", "refused"]
    assert fcu_b2.version == fork.engine_forkchoice_updated_version()
    assert isinstance(fcu_b2.branches["applied"][-1], AssertHeadStep)

    # Round-trip through JSON keeps the discriminated step union intact.
    reloaded = BlockchainEngineReorgFixture.model_validate(
        fixture.json_dict_with_info()
    )
    assert reloaded.resolve("b2") == p["b2"].block_hash
    assert reloaded.resolve("genesis") == fixture.genesis.block_hash
    assert isinstance(reloaded.steps[6], ForkchoiceUpdatedStep)


def test_dag_validation_rejects_unknown_parent() -> None:  # noqa: D103
    with pytest.raises(ValueError, match="unknown parent"):
        ReorgTest(
            fork=Cancun,
            pre=pre_alloc(),
            blocks=[ReorgBlock(label="a1", parent="nope")],
            steps=[],
        ).validate_dag()


def test_dag_validation_rejects_duplicate_and_reserved_labels() -> None:  # noqa: D103
    with pytest.raises(ValueError, match="duplicate"):
        ReorgTest(
            fork=Cancun,
            pre=pre_alloc(),
            blocks=[ReorgBlock(label="a"), ReorgBlock(label="a")],
            steps=[],
        ).validate_dag()
    with pytest.raises(ValueError, match="reserved"):
        ReorgTest(
            fork=Cancun,
            pre=pre_alloc(),
            blocks=[ReorgBlock(label="genesis")],
            steps=[],
        ).validate_dag()


def test_step_validation_rejects_unknown_label() -> None:  # noqa: D103
    with pytest.raises(ValueError, match="unknown label"):
        ReorgTest(
            fork=Cancun,
            pre=pre_alloc(),
            blocks=[ReorgBlock(label="a1")],
            steps=[ForkchoiceUpdatedStep(head="a9")],
        ).validate_dag()


def test_step_validation_rejects_negative_tx_index() -> None:  # noqa: D103
    with pytest.raises(ValueError, match="negative transaction index"):
        ReorgTest(
            fork=Cancun,
            pre=pre_alloc(),
            blocks=[ReorgBlock(label="a1", txs=[tx(0, 1)])],
            steps=[
                AssertReceiptStep(tx=TxRef(block="a1", index=-1), block="a1")
            ],
        ).validate_dag()


def test_step_validation_rejects_out_of_range_tx_index() -> None:  # noqa: D103
    with pytest.raises(ValueError, match="has only 1 transaction"):
        ReorgTest(
            fork=Cancun,
            pre=pre_alloc(),
            blocks=[ReorgBlock(label="a1", txs=[tx(0, 1)])],
            steps=[
                AssertReceiptStep(tx=TxRef(block="a1", index=1), block="a1")
            ],
        ).validate_dag()


def test_fill_serializes_versions_and_tx_index_as_decimal_strings(
    default_t8n: TransitionTool,
) -> None:
    """FCU/getPayload versions and TxRef.index serialize as Number strings."""
    test = ReorgTest(
        fork=Cancun,
        genesis_environment=Environment(),
        pre=pre_alloc(),
        blocks=[ReorgBlock(label="a1", txs=[tx(0, 1), tx(1, 2)])],
        steps=[
            NewPayloadStep(block="a1"),
            ForkchoiceUpdatedStep(head="a1"),
            AssertReceiptStep(tx=TxRef(block="a1", index=1), block="a1"),
            ForkchoiceUpdatedStep(
                head="a1",
                payload_attributes=PayloadAttributes(
                    timestamp=0,
                    prev_randao=Hash(0),
                    suggested_fee_recipient=Address(0),
                ),
            ),
            GetPayloadStep(bind="p1", parent="a1"),
        ],
    )
    fixture = test.generate(
        t8n=default_t8n, fixture_format=BlockchainEngineReorgFixture
    ).fixture
    assert isinstance(fixture, BlockchainEngineReorgFixture)
    dumped = fixture.json_dict_with_info()
    fcu_step = dumped["steps"][1]
    assert fcu_step["version"] == str(
        Cancun.engine_forkchoice_updated_version()
    )
    receipt_step = dumped["steps"][2]
    assert receipt_step["tx"]["index"] == "1"
    get_payload_step = dumped["steps"][4]
    assert get_payload_step["version"] == str(
        Cancun.engine_get_payload_version()
    )


@pytest.mark.parametrize(
    "accounts",
    [
        pytest.param([], id="no_accounts"),
        pytest.param([Address(0x8253), Address(0x8254)], id="two_accounts"),
    ],
)
def test_fixture_config_carries_zero_nonce_storage_accounts(
    default_t8n: TransitionTool, accounts: List[Address]
) -> None:
    """
    The fixture's chain configuration names the EIP-8253 accounts the test
    was filled with, so a client that consumes it is given the same list.
    """
    test = ReorgTest(
        fork=Cancun,
        genesis_environment=Environment(),
        pre=pre_alloc(),
        blocks=[ReorgBlock(label="a1", txs=[tx(0, 1)])],
        steps=[NewPayloadStep(block="a1"), ForkchoiceUpdatedStep(head="a1")],
        zero_nonce_storage_accounts=accounts,
    )
    fixture = test.generate(
        t8n=default_t8n, fixture_format=BlockchainEngineReorgFixture
    ).fixture
    assert isinstance(fixture, BlockchainEngineReorgFixture)
    assert fixture.config.zero_nonce_storage_accounts == (accounts or None)


def test_build_request_version_follows_attributes_fork(
    default_t8n: TransitionTool,
) -> None:
    """A build request across a fork boundary uses the new fork's FCU."""
    test = ReorgTest(
        fork=BPO2ToAmsterdamAtTime15k,
        pre=Alloc().with_genesis_accounts(),
        blocks=[ReorgBlock(label="a1")],
        steps=[
            NewPayloadStep(block="a1"),
            ForkchoiceUpdatedStep(
                head="a1",
                payload_attributes=PayloadAttributes(
                    timestamp=15_000,
                    prev_randao=Hash(0),
                    suggested_fee_recipient=Address(0),
                ),
            ),
        ],
    )
    fixture = test.generate(
        t8n=default_t8n, fixture_format=BlockchainEngineReorgFixture
    ).fixture
    assert isinstance(fixture, BlockchainEngineReorgFixture)
    fcu = fixture.steps[1]
    assert isinstance(fcu, ForkchoiceUpdatedStep)
    assert fcu.version == Amsterdam.engine_forkchoice_updated_version()


@pytest.mark.parametrize(
    "fork,timestamp,version,shaped_like",
    [
        pytest.param(
            BPO2ToAmsterdamAtTime15k,
            15_000,
            3,
            BPO2ToAmsterdamAtTime15k.transitions_from(),
        ),
        pytest.param(BPO2ToAmsterdamAtTime15k, 14_990, 4, Amsterdam),
        pytest.param(Osaka, 14_990, 4, Amsterdam),
    ],
    ids=["v3_at_amsterdam_time", "v4_before_amsterdam", "v4_on_osaka"],
)
def test_build_request_fields_follow_the_pinned_version(
    default_t8n: TransitionTool,
    fork: Fork,
    timestamp: int,
    version: int,
    shaped_like: Fork,
) -> None:
    """
    A build request pinned to a method that does not match its timestamp
    carries that method's attribute fields, so the client's answer is the
    fork mismatch rather than a malformed structure.
    """
    test = ReorgTest(
        fork=fork,
        pre=Alloc().with_genesis_accounts(),
        blocks=[ReorgBlock(label="a1", timestamp=14_980)],
        steps=[
            NewPayloadStep(block="a1"),
            build_on_a1(
                timestamp,
                version=version,
                expect=[
                    Outcome(
                        id="unsupported",
                        error_code=EngineAPIError.UnsupportedFork,
                    )
                ],
            ),
        ],
    )
    fixture = test.generate(
        t8n=default_t8n, fixture_format=BlockchainEngineReorgFixture
    ).fixture
    assert isinstance(fixture, BlockchainEngineReorgFixture)
    fcu = fixture.steps[1]
    assert isinstance(fcu, ForkchoiceUpdatedStep)
    assert fcu.payload_attributes is not None
    for field in ("slot_number", "target_gas_limit"):
        present = getattr(fcu.payload_attributes, field) is not None
        assert (
            present
            == getattr(shaped_like, f"engine_payload_attribute_{field}")()
        )


def test_unsupported_fork_build_request_keeps_the_update(
    default_t8n: TransitionTool,
) -> None:
    """
    ``forkchoiceUpdatedV3`` with pre-Cancun attributes fails their
    validation with -38005 after the update applied, so the head moves.
    """
    test = ReorgTest(
        fork=ShanghaiToCancunAtTime15k,
        pre=Alloc().with_genesis_accounts(),
        blocks=[ReorgBlock(label="a1", timestamp=14_900)],
        steps=[
            NewPayloadStep(block="a1"),
            ForkchoiceUpdatedStep(
                head="a1",
                version=3,
                payload_attributes=PayloadAttributes(
                    timestamp=14_901,
                    prev_randao=Hash(0),
                    suggested_fee_recipient=Address(0),
                    withdrawals=[],
                    parent_beacon_block_root=Hash(1),
                ),
                expect=[
                    Outcome(
                        id="unsupported",
                        error_code=EngineAPIError.UnsupportedFork,
                    )
                ],
            ),
        ],
    )
    fixture = test.generate(
        t8n=default_t8n, fixture_format=BlockchainEngineReorgFixture
    ).fixture
    assert isinstance(fixture, BlockchainEngineReorgFixture)
    fcu = fixture.steps[1]
    assert isinstance(fcu, ForkchoiceUpdatedStep)
    head_check = fcu.branches["unsupported"][0]
    assert isinstance(head_check, AssertHeadStep)
    assert head_check.latest == "a1"


BUILT = [Outcome(id="built", status="VALID", payload_id="nonNull")]


def build_on_a1(timestamp: int, **kwargs: Any) -> ForkchoiceUpdatedStep:
    """A build request on ``a1``."""
    return ForkchoiceUpdatedStep(
        head="a1",
        payload_attributes=PayloadAttributes(
            timestamp=timestamp,
            prev_randao=Hash(0),
            suggested_fee_recipient=Address(0),
        ),
        **kwargs,
    )


@pytest.mark.parametrize(
    "second,retrieved_fork",
    [
        pytest.param(
            [build_on_a1(15_000, expect=BUILT)],
            Amsterdam,
            id="second_build_in_main_list",
        ),
        pytest.param(
            [
                ForkchoiceUpdatedStep(
                    head="a1",
                    expect=[Outcome(id="x", status="VALID")],
                    branches={"x": [build_on_a1(15_000, expect=BUILT)]},
                )
            ],
            Amsterdam,
            id="second_build_in_branch",
        ),
        pytest.param(
            [
                build_on_a1(
                    15_000,
                    version=3,
                    expect=[
                        Outcome(
                            id="unsupported",
                            error_code=EngineAPIError.UnsupportedFork,
                        )
                    ],
                )
            ],
            BPO2ToAmsterdamAtTime15k.transitions_from(),
            id="second_build_rejected",
        ),
    ],
)
def test_get_payload_version_follows_retrieved_build(
    default_t8n: TransitionTool, second: List[Step], retrieved_fork: Fork
) -> None:
    """
    ``getPayload`` takes the version of the build the consumer retrieves:
    the last one a non-error ``forkchoiceUpdated`` started, wherever it
    sits.
    """
    test = ReorgTest(
        fork=BPO2ToAmsterdamAtTime15k,
        pre=Alloc().with_genesis_accounts(),
        blocks=[ReorgBlock(label="a1", timestamp=14_980)],
        steps=[
            NewPayloadStep(block="a1"),
            build_on_a1(14_990, expect=BUILT),
            *second,
            GetPayloadStep(bind="p1", parent="a1"),
        ],
    )
    fixture = test.generate(
        t8n=default_t8n, fixture_format=BlockchainEngineReorgFixture
    ).fixture
    assert isinstance(fixture, BlockchainEngineReorgFixture)
    get_payload = fixture.steps[-1]
    assert isinstance(get_payload, GetPayloadStep)
    assert get_payload.version == retrieved_fork.engine_get_payload_version()


def test_bound_head_forkchoice_version_follows_its_build(
    default_t8n: TransitionTool,
) -> None:
    """
    A payload built across the fork boundary is a block of the new fork, so
    a ``forkchoiceUpdated`` to it takes the new fork's version.
    """
    test = ReorgTest(
        fork=BPO2ToAmsterdamAtTime15k,
        pre=Alloc().with_genesis_accounts(),
        blocks=[ReorgBlock(label="a1", timestamp=14_980)],
        steps=[
            NewPayloadStep(block="a1"),
            build_on_a1(15_000, expect=BUILT),
            GetPayloadStep(bind="p1", parent="a1"),
            NewPayloadStep(
                block="p1", expect=[Outcome(id="valid", status="VALID")]
            ),
            ForkchoiceUpdatedStep(head="p1"),
        ],
    )
    fixture = test.generate(
        t8n=default_t8n, fixture_format=BlockchainEngineReorgFixture
    ).fixture
    assert isinstance(fixture, BlockchainEngineReorgFixture)
    fcu = fixture.steps[-1]
    assert isinstance(fcu, ForkchoiceUpdatedStep)
    assert fcu.version == Amsterdam.engine_forkchoice_updated_version()


@pytest.mark.parametrize("field", ["version", "expect"])
def test_fixture_load_rejects_unfilled_step(
    default_t8n: TransitionTool, field: str
) -> None:
    """A fixture whose FCU lacks what filling supplies fails to load."""
    test = ReorgTest(
        fork=Cancun,
        pre=Alloc().with_genesis_accounts(),
        blocks=[ReorgBlock(label="a1")],
        steps=[NewPayloadStep(block="a1"), ForkchoiceUpdatedStep(head="a1")],
    )
    fixture = test.generate(
        t8n=default_t8n, fixture_format=BlockchainEngineReorgFixture
    ).fixture
    dumped = fixture.json_dict_with_info()
    del dumped["steps"][1][field]
    with pytest.raises(ValidationError, match=f"without {field}"):
        BlockchainEngineReorgFixture.model_validate(dumped)


@pytest.mark.parametrize(
    "make,rejected",
    [
        (
            lambda label: ReorgBlock(label=label),
            ("genesis", "zero", "latest", "null", "any"),
        ),
        (
            lambda label: NewPayloadStep(block=label),
            ("genesis", "zero", "latest", "null", "any"),
        ),
        # "genesis"/"zero" are legitimate FCU head values, not reserved here.
        (
            lambda label: ForkchoiceUpdatedStep(head=label),
            ("latest", "null", "any"),
        ),
        # "genesis"/"latest" are legitimate assertState.at values.
        (
            lambda label: AssertStateStep(at=label, accounts={}),
            ("zero", "null", "any"),
        ),
    ],
)
def test_block_label_rejects_reserved_names(
    make: Callable[[str], Any], rejected: Tuple[str, ...]
) -> None:
    """A ``BlockLabel`` field rejects every reserved name at construction."""
    for label in rejected:
        with pytest.raises(ValidationError, match="reserved"):
            make(label)


def test_post_field_rejects_nonempty_alloc() -> None:
    """A DAG has no single final block; fixture-wide `post` is rejected."""
    with pytest.raises(ValueError, match="fixture-wide `post`"):
        ReorgTest(
            fork=Cancun,
            pre=pre_alloc(),
            post=Alloc({RECIPIENT: Account(balance=1)}),
            blocks=[ReorgBlock(label="a1")],
            steps=[],
        )


def test_engine_api_error_code_rejected_on_block() -> None:
    """A block's Engine API error belongs on the delivering step, not it."""
    with pytest.raises(ValueError, match="engine_api_error_code"):
        ReorgTest(
            fork=Cancun,
            pre=pre_alloc(),
            blocks=[
                ReorgBlock(
                    label="a1",
                    engine_api_error_code=EngineAPIError.InvalidParams,
                )
            ],
            steps=[],
        )


@pytest.mark.parametrize(
    "invalid",
    [
        {"exception": BlockException.INVALID_STATE_ROOT},
        {"engine_new_payload_block_hash": Hash(0xBAD)},
    ],
    ids=["exception", "corrupted_payload"],
)
def test_expected_post_state_rejected_on_invalid_block(invalid: dict) -> None:
    """An invalid block's own post-state never becomes canonical."""
    with pytest.raises(ValueError, match="invalid block is not supported"):
        ReorgTest(
            fork=Cancun,
            pre=pre_alloc(),
            blocks=[
                ReorgBlock(
                    label="a1",
                    expected_post_state=Alloc({RECIPIENT: Account(balance=1)}),
                    **invalid,
                )
            ],
            steps=[],
        )


def test_expected_post_state_mismatch_fails_fill(
    default_t8n: TransitionTool,
) -> None:
    """A block's own `expected_post_state` is verified against its result."""
    test = ReorgTest(
        fork=Cancun,
        pre=pre_alloc(),
        blocks=[
            ReorgBlock(
                label="a1",
                txs=[tx(0, 1)],
                expected_post_state=Alloc({RECIPIENT: Account(balance=999)}),
            )
        ],
        steps=[NewPayloadStep(block="a1"), ForkchoiceUpdatedStep(head="a1")],
    )
    with pytest.raises(Account.BalanceMismatchError):
        test.generate(
            t8n=default_t8n, fixture_format=BlockchainEngineReorgFixture
        )


def test_expected_post_state_resolves_fees_on_its_own_branch(
    default_t8n: TransitionTool,
) -> None:
    """
    A relative expectation resolves a transaction's fees where it landed on
    the block's own branch, not on a sibling built later that included it.
    """
    on_branch, on_sibling = Address(0xFEE1), Address(0xFEE2)
    test = ReorgTest(
        fork=Cancun,
        pre=pre_alloc(),
        blocks=[
            ReorgBlock(label="a1", txs=[tx(0, 1)], fee_recipient=on_branch),
            ReorgBlock(
                label="b1",
                parent=GENESIS_LABEL,
                txs=[tx(0, 1)],
                fee_recipient=on_sibling,
            ),
            ReorgBlock(
                label="a2",
                parent="a1",
                expected_post_state=Alloc(
                    {
                        on_branch: Account(
                            balance_change=Tip(tx(0, 1), gas=21_000)
                        )
                    }
                ),
            ),
        ],
        steps=[],
    )
    test.generate(t8n=default_t8n, fixture_format=BlockchainEngineReorgFixture)


def test_assert_state_mismatch_fails_fill(
    default_t8n: TransitionTool,
) -> None:
    """An authored assertState must match the filler's own state."""
    test = ReorgTest(
        fork=Cancun,
        pre=pre_alloc(),
        blocks=[ReorgBlock(label="a1", txs=[tx(0, 1)])],
        steps=[
            NewPayloadStep(block="a1"),
            ForkchoiceUpdatedStep(head="a1"),
            AssertStateStep(
                accounts={RECIPIENT: AccountExpectation(balance=2)}
            ),
        ],
    )
    with pytest.raises(ValueError, match="assertState at 'a1': balance"):
        test.generate(
            t8n=default_t8n, fixture_format=BlockchainEngineReorgFixture
        )
