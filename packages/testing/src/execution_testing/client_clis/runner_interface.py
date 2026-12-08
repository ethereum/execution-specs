"""
Output of client test runners (`blocktest`, `enginetest`, `buildtest`).

The interface is described in `docs/running_tests/consume/client_runners.md`;
the docs build renders their JSON Schemas on a page it links to. A runner
reports the client's own error for each rejection, and
`check_rejection_reasons` reads it through the client's exception mapper.
"""

import re
from dataclasses import dataclass
from typing import Any, Dict, List, Literal, Mapping, Tuple

from pydantic import ConfigDict, Field, JsonValue

from execution_testing.base_types import (
    CamelModel,
    EthereumTestRootModel,
    Hash,
)
from execution_testing.exceptions import ExceptionMapper


class RunnerModel(CamelModel):
    """Base for runner output: clients may add keys, which are kept."""

    model_config = ConfigDict(extra="allow")


class Rejection(RunnerModel):
    """A block or payload the client rejected."""

    index: int = Field(
        ge=0,
        description=(
            "Position in the fixture's `blocks` or `engineNewPayloads`, "
            "from 0."
        ),
    )
    hash: Hash | None = Field(
        default=None,
        description="The rejected block's hash, when the client computed one.",
    )
    error: str = Field(
        description=(
            "The client's own message, untranslated. A JSON-RPC error reads "
            '"<code>: <message>", plus ": <data>" when it carries data.'
        ),
    )


class FixtureResult(RunnerModel):
    """The outcome of one fixture."""

    name: str = Field(
        description="The fixture's key in the fixture file, verbatim.",
    )
    passed: bool = Field(
        alias="pass",
        description=(
            "Whether the fixture's expected outcome (valid, or rejected) "
            "was met, whatever the reason given."
        ),
    )
    rejections: List[Rejection] = Field(
        description=(
            "Every block or payload the client rejected, in fixture order."
        ),
    )


class RunnerResults(EthereumTestRootModel[List[FixtureResult]]):
    """The JSON array a runner prints on stdout: one object per fixture."""

    root: List[FixtureResult]


class Mismatch(RunnerModel):
    """A field of a fixture's payload in which the built payload differs."""

    index: int = Field(
        ge=0,
        description="Position of the payload in `engineNewPayloads`, from 0.",
    )
    field: str = Field(
        description=(
            "The field's name as in the payload JSON, such as `stateRoot`, "
            "or `executionRequests`."
        ),
    )
    expected: JsonValue = Field(
        description="The fixture's value, as in the payload JSON.",
    )
    got: JsonValue = Field(
        description="The built value, as in the payload JSON.",
    )


class BuildFixtureResult(FixtureResult):
    """The outcome of one fixture under `buildtest`."""

    built: int = Field(
        ge=0,
        description="The number of payloads the client built.",
    )
    mismatches: List[Mismatch] = Field(
        description=(
            "Every field of a fixture's payload in which the built "
            "payload differs, in fixture order."
        ),
    )


class BuildRunnerResults(EthereumTestRootModel[List[BuildFixtureResult]]):
    """The JSON array `buildtest` prints on stdout: one object per fixture."""

    root: List[BuildFixtureResult]


class BalExecution(RunnerModel):
    """The executor that ran one block, printed with `--bal-report`."""

    event: Literal["balExecution"]
    block: int = Field(ge=0, description="The block number.")
    hash: Hash = Field(description="The block hash.")
    path: Literal["parallel", "sequential"] = Field(
        description="The executor that ran the block.",
    )
    reason: str = Field(
        description=(
            "Why the block took its path: `withheld`, `bad-access-list`, "
            "`disabled`, `no-access-list`, `pre-amsterdam`, a lowercase "
            "client-specific name, or empty for `parallel`."
        ),
    )


class BalFallback(RunnerModel):
    """A sequential rerun after the parallel executor failed on a block."""

    event: Literal["balFallback"]
    block: int = Field(ge=0, description="The block number.")
    hash: Hash = Field(description="The block hash.")
    parallel_error: str = Field(
        description="The parallel executor's error.",
    )
    sequential_result: Literal["valid", "invalid"] = Field(
        description="The sequential rerun's verdict, which the block keeps.",
    )
    sequential_error: str = Field(
        description="The sequential rerun's error, empty when valid.",
    )


NO_VERDICT = re.compile(
    r"unknown ancestor|\bSYNCING\b|\bACCEPTED\b|\bsyncing\b"
)
"""
An answer that judges nothing: the payload status `SYNCING` or `ACCEPTED`,
or an unknown-ancestor error, given when the client cannot find the parent.
"""

NO_VERDICT_ALLOWED = frozenset({"BlockException.INVALID_BLOCK_NUMBER"})
"""
Expected exceptions an answer without a verdict may stand for. A payload
whose number is off from its parent's names a parent the client cannot
find by number, and the Engine API allows `SYNCING` for it.
"""


@dataclass(frozen=True)
class ReasonMismatch:
    """A rejection whose error does not name the exception expected."""

    index: int
    """Position in the fixture's `blocks` or `engineNewPayloads`, from 0."""
    expected: str
    """The exception the fixture expects, alternatives joined by `|`."""
    error: str
    """The client's own error."""
    problem: Literal["wrong", "unmapped", "no-verdict"]
    """
    `wrong` when the mapper reads the error as other exceptions,
    `unmapped` when it reads it as none, and `no-verdict` when the client
    answered without judging the block (see `NO_VERDICT`).
    """
    read_as: Tuple[str, ...] = ()
    """The exceptions the mapper reads the error as, for `wrong`."""


def expected_rejections(fixture: Mapping[str, Any]) -> Dict[int, str]:
    """
    Return the exception expected at each index a fixture expects rejected.

    A block's `expectException` or a payload's `validationError`. A payload
    with an `errorCode` expects a JSON-RPC error, whose code is the reason,
    so it is left out.
    """
    expected = {
        index: str(block["expectException"])
        for index, block in enumerate(fixture.get("blocks", []))
        if block.get("expectException")
    }
    for index, payload in enumerate(fixture.get("engineNewPayloads", [])):
        if payload.get("validationError") and payload.get("errorCode") is None:
            expected[index] = str(payload["validationError"])
    return expected


def check_rejection_reasons(
    result: FixtureResult,
    fixture: Mapping[str, Any],
    mapper: ExceptionMapper,
) -> List[ReasonMismatch]:
    """
    Read each rejection the fixture expects through the client's mapper.

    A runner reports the client's error without reading it, so its `pass`
    holds whatever the reason. Each rejection at an index the fixture
    expects rejected is read here. An error read as none of the expected
    exceptions is `wrong`. An error the mapper cannot read is `unmapped`,
    and fails as well, as hive's strict exception matching does. An answer
    without a verdict is `no-verdict`, except for an exception in
    `NO_VERDICT_ALLOWED`. A rejection at any other index is a failed
    outcome, which `pass` already reports, so it is not read here.
    """
    expected = expected_rejections(fixture)
    mismatches: List[ReasonMismatch] = []
    for rejection in result.rejections:
        names = expected.get(rejection.index)
        if names is None:
            continue
        allowed = set(names.split("|"))
        read = mapper.message_to_exception(rejection.error)
        if isinstance(read, list):
            read_as = tuple(str(exception) for exception in read)
            if allowed.isdisjoint(read_as):
                mismatches.append(
                    ReasonMismatch(
                        rejection.index,
                        names,
                        rejection.error,
                        "wrong",
                        read_as,
                    )
                )
        elif NO_VERDICT.search(rejection.error):
            if allowed.isdisjoint(NO_VERDICT_ALLOWED):
                mismatches.append(
                    ReasonMismatch(
                        rejection.index, names, rejection.error, "no-verdict"
                    )
                )
        else:
            mismatches.append(
                ReasonMismatch(
                    rejection.index, names, rejection.error, "unmapped"
                )
            )
    return mismatches
