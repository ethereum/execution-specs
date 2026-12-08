"""Test the models of client test runner output."""

from typing import Any, Dict

import pytest
from pydantic import ValidationError

from execution_testing.client_clis.runner_interface import (
    BalExecution,
    BalFallback,
    BuildFixtureResult,
    BuildRunnerResults,
    FixtureResult,
    Mismatch,
    ReasonMismatch,
    RunnerResults,
    check_rejection_reasons,
)
from execution_testing.exceptions import (
    BlockException,
    ExceptionMapper,
    TransactionException,
)

BLOCK_HASH = "0x" + "ab" * 32
OTHER_HASH = "0x" + "cd" * 32


class ClientMapper(ExceptionMapper):
    """A client's mapper that reads two of its errors."""

    mapping_substring = {
        TransactionException.NONCE_MISMATCH_TOO_HIGH: "nonce too high",
        BlockException.INVALID_GAS_USED: "gas used mismatch",
    }
    mapping_regex = {}


NONCE = "TransactionException.NONCE_MISMATCH_TOO_HIGH"
GAS_USED = "BlockException.INVALID_GAS_USED"
NUMBER = "BlockException.INVALID_BLOCK_NUMBER"


def reasons(
    fixture: Dict[str, Any], *rejections: Dict[str, Any]
) -> list[ReasonMismatch]:
    """Check one result, whose rejections are given, against `fixture`."""
    result = FixtureResult.model_validate(
        {"name": "t", "pass": True, "rejections": list(rejections)}
    )
    return check_rejection_reasons(result, fixture, ClientMapper())


def blocks(*expected: str | None) -> Dict[str, Any]:
    """A block fixture expecting each given exception, or a valid block."""
    return {
        "blocks": [
            {"expectException": e} if e else {"blockHeader": {}}
            for e in expected
        ]
    }


def test_a_reason_read_as_one_expected_exception_passes() -> None:
    """An error the mapper reads as any of the alternatives matches."""
    fixture = blocks(None, f"{GAS_USED}|{NONCE}")
    assert reasons(fixture, {"index": 1, "error": "nonce too high"}) == []


def test_a_reason_read_as_another_exception_is_wrong() -> None:
    """The mapper reads the error, as an exception the fixture does not."""
    fixture = blocks(None, GAS_USED)
    assert reasons(fixture, {"index": 1, "error": "nonce too high"}) == [
        ReasonMismatch(1, GAS_USED, "nonce too high", "wrong", (NONCE,))
    ]


def test_an_error_the_mapper_cannot_read_is_unmapped() -> None:
    """An unread error fails, as strict exception matching does in hive."""
    fixture = blocks(None, GAS_USED)
    assert reasons(fixture, {"index": 1, "error": "bad block"}) == [
        ReasonMismatch(1, GAS_USED, "bad block", "unmapped")
    ]


def test_every_rejection_the_fixture_expects_is_read() -> None:
    """A fixture expecting several rejections has each one read."""
    fixture = blocks(None, NONCE, None, GAS_USED)
    assert reasons(
        fixture,
        {"index": 1, "error": "nonce too high"},
        {"index": 3, "error": "nonce too high"},
    ) == [ReasonMismatch(3, GAS_USED, "nonce too high", "wrong", (NONCE,))]


def test_a_rejection_the_fixture_does_not_expect_is_not_read() -> None:
    """Rejecting a valid block is a failed outcome, not a wrong reason."""
    assert (
        reasons(blocks(None, None), {"index": 0, "error": "bad block"}) == []
    )


def test_an_answer_without_a_verdict() -> None:
    """
    `SYNCING` judges nothing, so it fails as a reason, except for an
    invalid block number, whose parent the client cannot find by number.
    """
    payloads = {
        "engineNewPayloads": [
            {"validationError": NUMBER},
            {"validationError": GAS_USED},
        ]
    }
    assert reasons(
        payloads,
        {"index": 0, "error": "SYNCING"},
        {"index": 1, "error": "SYNCING"},
    ) == [ReasonMismatch(1, GAS_USED, "SYNCING", "no-verdict")]


def test_a_payload_expecting_an_error_code_is_left_to_its_code() -> None:
    """A JSON-RPC error's code is its reason, which a runner may compare."""
    payloads = {
        "engineNewPayloads": [
            {"validationError": GAS_USED, "errorCode": -32602},
        ]
    }
    assert reasons(payloads, {"index": 0, "error": "-32602: bad"}) == []


def test_results_round_trip_keeps_pass_and_client_keys() -> None:
    """`pass` keeps its name on output, and keys a client adds survive."""
    raw = (
        '[{"name": "test_x[fork_Amsterdam-blockchain_test]", "pass": true,'
        ' "rejections": [{"index": 1, "hash": "' + BLOCK_HASH + '",'
        ' "error": "-38003: invalid"}], "fork": "Amsterdam"}]'
    )
    results = RunnerResults.model_validate_json(raw)
    result = results.root[0]
    assert result.passed
    assert result.model_extra == {"fork": "Amsterdam"}
    assert (
        RunnerResults.model_validate_json(
            results.model_dump_json(by_alias=True)
        )
        == results
    )


def test_rejection_hash_is_optional() -> None:
    """A rejection without a hash, as for a block that fails to decode."""
    results = RunnerResults.model_validate_json(
        '[{"name": "t", "pass": true,'
        ' "rejections": [{"index": 0, "error": "rlp: too short"}]}]'
    )
    assert results.root[0].rejections[0].hash is None


@pytest.mark.parametrize(
    "line",
    [
        pytest.param(
            '{"event": "balExecution", "block": 1, "hash": "'
            + BLOCK_HASH
            + '", "path": "serial", "reason": ""}',
            id="unknown_path",
        ),
        pytest.param(
            '{"event": "balFallback", "block": 1, "hash": "'
            + BLOCK_HASH
            + '", "parallelError": "x", "sequentialResult": "ok",'
            ' "sequentialError": ""}',
            id="unknown_sequential_result",
        ),
    ],
)
def test_report_lines_reject_unknown_values(line: str) -> None:
    """Values outside the page's sets fail validation."""
    model = BalExecution if '"balExecution"' in line else BalFallback
    with pytest.raises(ValidationError):
        model.model_validate_json(line)


def test_report_lines_accept_page_values() -> None:
    """Every `path` and `sequentialResult` value the page lists validates."""
    common = {"block": 12, "hash": BLOCK_HASH}
    for path in ("parallel", "sequential"):
        BalExecution.model_validate(
            common | {"event": "balExecution", "path": path, "reason": ""}
        )
    for result in ("valid", "invalid"):
        BalFallback.model_validate(
            common
            | {"event": "balFallback", "parallelError": "x"}
            | {"sequentialResult": result, "sequentialError": ""}
        )


def test_schemas_use_wire_names() -> None:
    """The generated schemas name fields as runners print them."""
    result_schema = RunnerResults.model_json_schema(by_alias=True)
    fixture_result = result_schema["$defs"]["FixtureResult"]["properties"]
    assert set(fixture_result) == {"name", "pass", "rejections"}
    fallback = BalFallback.model_json_schema(by_alias=True)["properties"]
    assert {"parallelError", "sequentialResult", "sequentialError"} <= set(
        fallback
    )


def test_build_results_round_trip_keeps_mismatch_values() -> None:
    """A mismatch keeps any JSON value, and the results round-trip."""
    raw = (
        '[{"name": "test_x[fork_Prague-blockchain_test_engine]",'
        ' "pass": false, "rejections": [], "built": 2, "mismatches": ['
        '{"index": 1, "field": "stateRoot", "expected": "' + BLOCK_HASH + '",'
        ' "got": "' + OTHER_HASH + '"},'
        ' {"index": 1, "field": "executionRequests", "expected": ["0x01"],'
        ' "got": []}]}]'
    )
    results = BuildRunnerResults.model_validate_json(raw)
    result = results.root[0]
    assert not result.passed
    assert result.built == 2
    assert [mismatch.field for mismatch in result.mismatches] == [
        "stateRoot",
        "executionRequests",
    ]
    assert result.mismatches[1].expected == ["0x01"]
    assert (
        BuildRunnerResults.model_validate_json(
            results.model_dump_json(by_alias=True)
        )
        == results
    )


@pytest.mark.parametrize("missing", ["built", "mismatches"])
def test_build_results_require_build_keys(missing: str) -> None:
    """`buildtest` results without `built` or `mismatches` fail validation."""
    result = {
        "name": "t",
        "pass": True,
        "rejections": [],
        "built": 0,
        "mismatches": [],
    }
    del result[missing]
    with pytest.raises(ValidationError):
        BuildFixtureResult.model_validate(result)


def test_build_results_reject_negative_numbers() -> None:
    """A negative `built` count or mismatch index fails validation."""
    with pytest.raises(ValidationError):
        BuildFixtureResult.model_validate(
            {
                "name": "t",
                "pass": True,
                "rejections": [],
                "built": -1,
                "mismatches": [],
            }
        )
    with pytest.raises(ValidationError):
        Mismatch.model_validate(
            {"index": -1, "field": "gasUsed", "expected": "0x1", "got": "0x2"}
        )


def test_shared_results_read_build_output() -> None:
    """A harness that reads only `pass` can parse `buildtest` output too."""
    results = RunnerResults.model_validate_json(
        '[{"name": "t", "pass": true, "rejections": [], "built": 1,'
        ' "mismatches": []}]'
    )
    assert results.root[0].passed
    assert results.root[0].model_extra == {"built": 1, "mismatches": []}


def test_build_schema_uses_wire_names() -> None:
    """The `buildtest` schema adds its two keys to the shared ones."""
    schema = BuildRunnerResults.model_json_schema(by_alias=True)
    fixture_result = schema["$defs"]["BuildFixtureResult"]["properties"]
    assert set(fixture_result) == {
        "name",
        "pass",
        "rejections",
        "built",
        "mismatches",
    }
    mismatch = schema["$defs"]["Mismatch"]["properties"]
    assert set(mismatch) == {"index", "field", "expected", "got"}
