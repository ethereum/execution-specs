"""Test that `consume direct` reports why a test failed."""

import json
from pathlib import Path
from typing import Any, Dict, Type

import pytest

from execution_testing.client_clis.clis.besu import BesuFixtureConsumer
from execution_testing.client_clis.clis.erigon import ErigonFixtureConsumer
from execution_testing.client_clis.clis.evmone import (
    EvmOneStateFixtureConsumer,
)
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


def test_besu_state_test(tmp_path: Path) -> None:
    """One failed state test must not hide the others in its file."""
    rows = [
        {"test": "good", "pass": True},
        {"test": "bad", "pass": False, "error": REASON},
    ]
    stdout = "\n".join(json.dumps(row) for row in rows)
    path = tmp_path / "fixture.json"
    tool = BesuFixtureConsumer(binary=fake_client(tmp_path, stdout, 1))
    tool.consume_state_test(path, "good")
    with pytest.raises(FixtureFailedError, match=REASON):
        tool.consume_state_test(path, "bad")


@pytest.mark.parametrize(
    "stdout,exit_code",
    [('{"test": "good", "pass": true}', 1), ("", 1), ("", 2)],
)
def test_besu_state_test_crash(
    tmp_path: Path, stdout: str, exit_code: int
) -> None:
    """A bad exit code without a failed result is an error, with the logs."""
    binary = fake_client(tmp_path, stdout, exit_code)
    with pytest.raises(Exception, match="client logs") as error:
        BesuFixtureConsumer(binary=binary).consume_state_test(
            tmp_path / "fixture.json", "good"
        )
    assert not isinstance(error.value, FixtureFailedError)


@pytest.mark.parametrize(
    "first", [{}, {"failures": [{"failure": "another reason"}]}]
)
def test_evmone_quotes_the_failed_test(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, first: Dict[str, Any]
) -> None:
    """Evmone runs whole files, so quote the right test's reason."""
    tests = [
        {"name": "first", **first},
        {"name": "second", "failures": [{"failure": REASON}]},
    ]
    monkeypatch.setattr(
        EvmOneStateFixtureConsumer,
        "consume_test_file",
        lambda *_, **__: {"testsuites": [{"testsuite": tests}]},
    )
    tool = EvmOneStateFixtureConsumer(binary=tmp_path / "evmone-statetest")
    with pytest.raises(FixtureFailedError) as error:
        tool.consume_test(tmp_path / "fixture.json", "second")
    assert error.value.reason == REASON


BESU_BLOCK_TEST = f"""\
Running iteration 0
Running a.py::test_x[fork_A]
{REASON}

================================================================================
TEST SUMMARY
================================================================================
Total tests:  1
Passed:       0
Failed:       1

Failed tests:
  - a.py::test_x[fork_A]: {REASON}
================================================================================
"""


def test_besu_block_test_reason(tmp_path: Path) -> None:
    """Quote only the reason, and keep the rest of the output for `-v`."""
    binary = fake_client(tmp_path, BESU_BLOCK_TEST, 1)
    with pytest.raises(FixtureFailedError) as error:
        BesuFixtureConsumer(binary=binary).consume_blockchain_test(
            tmp_path / "fixture.json", "a.py::test_x[fork_A]"
        )
    assert error.value.reason == REASON
    assert "Running iteration 0" in str(error.value)


@pytest.mark.parametrize(
    "said", [{}, {"error": "Out of gas"}, {"validationError": "bad nonce"}]
)
def test_besu_state_test_reason(tmp_path: Path, said: Dict[str, str]) -> None:
    """Besu doesn't say that hashes differ, so show the ones it got."""
    row = {"test": "t", "pass": False, "stateRoot": "0xab", **said}
    binary = fake_client(
        tmp_path, json.dumps(row | {"postLogsHash": "0xc"}), 1
    )
    with pytest.raises(FixtureFailedError) as error:
        BesuFixtureConsumer(binary=binary).consume_state_test(
            tmp_path / "fixture.json", "t"
        )
    assert error.value.reason.splitlines() == [
        *said.values(),
        "ended with state root 0xab",
        "and logs hash 0xc",
    ]
