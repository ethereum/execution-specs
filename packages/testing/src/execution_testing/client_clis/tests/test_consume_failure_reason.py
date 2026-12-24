"""Test that `consume direct` reports why a blockchain test failed."""

import json
from pathlib import Path
from typing import Type

import pytest

from execution_testing.client_clis.clis.besu import BesuFixtureConsumer
from execution_testing.client_clis.clis.erigon import ErigonFixtureConsumer
from execution_testing.client_clis.clis.geth import GethFixtureConsumer
from execution_testing.client_clis.fixture_consumer_tool import (
    FixtureConsumerTool,
    FixtureFailedError,
)

REASON = "last block hash validation mismatch"
JSON_FAILED = json.dumps([{"name": "t", "pass": False, "error": REASON}])
JSON_PASSED = json.dumps([{"name": "t", "pass": True}])


def fake_client(
    tmp_path: Path, stdout: str, exit_code: int, stderr: str = "client logs"
) -> Path:
    """Create a client that prints fixed output and exits."""
    (tmp_path / "stdout").write_text(stdout)
    (tmp_path / "stderr").write_text(stderr)
    binary = tmp_path / "client"
    binary.write_text(
        f"#!/bin/sh\ncat '{tmp_path}/stdout'\n"
        f"cat '{tmp_path}/stderr' >&2\nexit {exit_code}\n"
    )
    binary.chmod(0o755)
    return binary


@pytest.mark.parametrize(
    "consumer,stdout",
    [
        pytest.param(GethFixtureConsumer, JSON_FAILED, id="geth"),
        pytest.param(ErigonFixtureConsumer, JSON_FAILED, id="erigon"),
        pytest.param(BesuFixtureConsumer, f"Failed: 1\n{REASON}\n", id="besu"),
    ],
)
@pytest.mark.parametrize("exit_code", [0, 1])
def test_reason_is_shown(
    tmp_path: Path,
    consumer: Type[FixtureConsumerTool],
    stdout: str,
    exit_code: int,
) -> None:
    """Runners exit 0 or 1 on a failed test; both must show the reason."""
    tool = consumer(binary=fake_client(tmp_path, stdout, exit_code))
    with pytest.raises(FixtureFailedError, match=REASON) as error:
        tool.consume_blockchain_test(  # type: ignore[attr-defined]
            fixture_path=tmp_path / "fixture.json"
        )
    assert error.value.reason.endswith(REASON)
    # `-v` shows the whole message.
    assert "Command:\n" in str(error.value)
    assert "client logs" in str(error.value)


@pytest.mark.parametrize(
    "consumer,passed",
    [
        pytest.param(GethFixtureConsumer, JSON_PASSED, id="geth"),
        pytest.param(ErigonFixtureConsumer, JSON_PASSED, id="erigon"),
        pytest.param(BesuFixtureConsumer, "Failed: 0\n", id="besu"),
    ],
)
@pytest.mark.parametrize(
    "exit_code,has_output", [(1, True), (1, False), (2, True)]
)
def test_crash_never_passes(
    tmp_path: Path,
    consumer: Type[FixtureConsumerTool],
    passed: str,
    exit_code: int,
    has_output: bool,
) -> None:
    """A bad exit code without a failed result is an error, with the logs."""
    stdout = passed if has_output else ""
    tool = consumer(binary=fake_client(tmp_path, stdout, exit_code))
    with pytest.raises(Exception, match="client logs"):
        tool.consume_blockchain_test(  # type: ignore[attr-defined]
            fixture_path=tmp_path / "fixture.json"
        )
