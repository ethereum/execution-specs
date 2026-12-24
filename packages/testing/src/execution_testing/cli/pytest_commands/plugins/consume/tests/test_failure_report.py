"""Test the short failure report of `consume direct`."""

from io import StringIO
from types import SimpleNamespace
from typing import Any, Dict, List, cast

import pytest
from _pytest._io import TerminalWriter
from _pytest.terminal import TerminalReporter

from execution_testing.client_clis import FixtureFailedError

from ..direct.failure_report import (
    Writer,
    compare,
    group_failures,
    next_steps,
    parameters,
    write_clients,
    write_crash,
    write_group,
    write_report,
)

WANT, HAVE = "1" * 64, "c8ab" * 16
OVERFLOW = "BlockException.GAS_USED_OVERFLOW"
NAME = "tests/eip1_x/test_a.py::test_gas"


def blocks(*expected: str | None) -> Dict[str, Any]:
    """Create a blockchain fixture; name the exception of invalid blocks."""
    return {
        "blocks": [{"expectException": e} if e else {} for e in expected],
        "lastblockhash": f"0x{WANT}",
    }


def state(**post: str) -> Dict[str, Any]:
    """Create a state fixture."""
    return {"post": {"Amsterdam": [{"hash": f"0x{WANT}", **post}]}}


def rejected(index: int) -> List[Dict[str, Any]]:
    """Create a runner's list of rejected blocks."""
    return [{"index": index, "error": "gas limit reached"}]


@pytest.mark.parametrize(
    "fixture,reason,rejections,spec,client,detail",
    [
        pytest.param(
            blocks(None),
            "insertion failed",
            rejected(0),
            "accepts the block",
            "rejects it",
            "gas limit reached",
            id="rejects_valid_block",
        ),
        pytest.param(
            blocks(None, None, None),
            "insertion failed",
            rejected(1),
            "accepts block 2 of 3",
            "rejects it",
            "gas limit reached",
            id="rejects_second_block",
        ),
        pytest.param(
            blocks(f"{OVERFLOW}|TransactionException.NONCE_IS_MAX"),
            f"expected {OVERFLOW}|TransactionException.NONCE_IS_MAX",
            [],
            "rejects the block: GAS_USED_OVERFLOW or NONCE_IS_MAX",
            "accepts it",
            f"expected {OVERFLOW}|TransactionException.NONCE_IS_MAX",
            id="accepts_invalid_block",
        ),
        pytest.param(
            blocks(OVERFLOW),
            f"balance: 1\nhash: {WANT}, {HAVE}",
            [],
            "rejects the block: GAS_USED_OVERFLOW",
            "accepts it",
            f"balance: 1\nhash: {WANT}, {HAVE}",
            id="accepts_invalid_block_and_shows_state",
        ),
        pytest.param(
            blocks(None),
            f"want: {WANT}, have: {HAVE}",
            [],
            "ends on block 111111…",
            "ends on block c8abc8…",
            f"want: {WANT}, have: {HAVE}",
            id="other_last_block",
        ),
        pytest.param(
            blocks(None),
            f"want: {WANT}, have: {HAVE} in test[index_{2**256 - 1}]",
            [],
            "ends on block 111111…",
            "ends on block c8abc8…",
            f"want: {WANT}, have: {HAVE} in test[index_{2**256 - 1}]",
            id="long_number_is_no_hash",
        ),
        pytest.param(
            state(),
            f"got {WANT[:-1]}0, want {WANT}",
            None,
            f"ends on state {WANT}",
            f"ends on state {WANT[:-1]}0",
            f"got {WANT[:-1]}0, want {WANT}",
            id="hashes_that_start_alike_are_shown_in_full",
        ),
        pytest.param(
            state(expectException="TransactionException.NONCE_IS_MAX"),
            "no error",
            None,
            "rejects the transaction: NONCE_IS_MAX",
            "disagrees",
            "no error",
            id="state_test_exception",
        ),
        # The client never got to the invalid block: don't say it accepted it.
        pytest.param(
            blocks(OVERFLOW),
            "can't read fixture",
            [],
            "rejects the block: GAS_USED_OVERFLOW",
            "disagrees",
            "can't read fixture",
            id="unclear_failure_is_quoted",
        ),
        pytest.param(
            blocks(None),
            "Failed: 1",
            None,
            "accepts the block",
            "disagrees",
            "Failed: 1",
            id="runner_without_rejections",
        ),
    ],
)
def test_compare(
    fixture: Dict[str, Any],
    reason: str,
    rejections: List[Dict[str, Any]] | None,
    spec: str,
    client: str,
    detail: str,
) -> None:
    """Say what the spec expects and what the client did, without guessing."""
    result = compare(
        fixture, FixtureFailedError(reason, rejections=rejections)
    )
    assert (result["spec"], result["client"]) == (spec, client)
    assert result["detail"] == detail


def test_parameters() -> None:
    """Show parameters as `name=value` where the ID makes that clear."""
    assert parameters(
        f"{NAME}[fork_Amsterdam-tx_type_1-refund_type_RefundTypes.CLEAR"
        "-blockchain_test-exceeds_True--typed_head_tx]"
    ) == [
        "fork=Amsterdam",
        "tx_type=1",
        "refund_type=CLEAR",
        "exceeds=True",
        "typed_head_tx",
    ]


def result(consumer: int, case: int, detail: str | None) -> Dict[str, Any]:
    """Create a client's result: failed for `detail`, or passed if `None`."""
    base = {
        "consumer": consumer,
        "test": f"{NAME}[fork_Amsterdam-tx_type_{case}-blockchain_test]",
        "format": "blockchain_test",
    }
    if detail is None:
        return base
    return base | {
        "spec": "accepts the block",
        "agree": "accepts it",
        "client": "rejects it",
        "detail": detail,
        "description": "Check the gas.\n\nMore details.",
        "url": "https://github.com/x/y/blob/abc/tests/eip1_x/test_a.py#L7",
        "reference": "https://example.org/eip-1.md",
    }


def test_grouping() -> None:
    """Group cases by cause: other numbers are fine, other reasons aren't."""
    groups = group_failures(
        [
            result(0, 0, "invalid gas used 21685"),
            result(0, 1, "invalid gas used 21000"),
            result(0, 2, "bad nonce"),
            result(0, 3, None),
        ]
    )
    assert [len(group) for group in groups] == [2, 1]


@pytest.fixture
def screen() -> StringIO:
    """Collect what is written."""
    return StringIO()


@pytest.fixture
def out(screen: StringIO) -> Writer:
    """Create a writer that isn't connected to a terminal."""
    writer = TerminalWriter(file=screen)
    reporter = SimpleNamespace(
        _tw=writer, isatty=False, write_line=writer.line
    )
    return Writer(cast(TerminalReporter, reporter))


def test_output(screen: StringIO, out: Writer) -> None:
    """Show the whole report, plain and with full links for scripts."""
    results = [
        result(0, 0, None),
        result(1, 0, f"gas limit reached in 0x{HAVE}"),
        result(0, 1, None),
        result(1, 1, None),
    ]
    labels = ["geth", "erigon"]
    groups = group_failures(results)
    write_group(out, groups[0], labels, "abc", show_format=False)
    write_clients(out, results, labels, ["1.17", "3.10"])
    assert screen.getvalue() == (
        "✗ test_gas\n"
        "│ i Check the gas.\n"
        "│ ≡ fork=Amsterdam  tx_type=0\n"
        "│ ↗ tests/eip1_x/test_a.py:7\n"
        "│\n"
        "├─ spec    accepts the block"
        " · ↗ EIP-1 https://example.org/eip-1.md\n"
        "├─ geth    accepts it\n"
        "└─ erigon  rejects it\n"
        f"           gas limit reached in 0x{HAVE}\n"
        "\n"
        "✓ geth    2 passed            1.17\n"
        "✗ erigon  1 passed  1 failed  3.10\n"
    )


def test_link_to_other_commit(screen: StringIO, out: Writer) -> None:
    """Link to the web if the local file may have changed."""
    group = group_failures([result(0, 0, "bad")])[0]
    write_group(out, group, ["geth"], "other", show_format=False)
    assert "/blob/abc/tests/eip1_x/test_a.py#L7" in screen.getvalue()


@pytest.mark.parametrize(
    "geth,erigon,hint",
    [
        ("bad", "bad", "Both clients say the same"),
        ("bad", None, "See what geth was doing"),
        (None, None, "Everyone agrees with the spec on this test."),
    ],
)
def test_next_steps(geth: str | None, erigon: str | None, hint: str) -> None:
    """Point at the test only if every client fails it the same way."""
    results = [result(0, 0, geth), result(1, 0, erigon)]
    groups = group_failures(results)
    steps = next_steps(groups, results, ["geth", "erigon"], [], "")
    texts = [text for text, _ in steps]
    assert any(text.startswith(hint) for text in texts)
    same = [text for text in texts if "say the same" in text]
    assert bool(same) == bool(geth and erigon)


@pytest.mark.parametrize(
    "geth,erigon,same",
    [
        pytest.param({}, {"detail": "other words"}, True, id="same_block"),
        pytest.param({}, {"spec": "accepts block 2"}, False, id="other_block"),
        pytest.param(
            {"client": "disagrees", "detail": "bad nonce"},
            {"client": "disagrees", "detail": "disk full"},
            False,
            id="unclear_reasons",
        ),
    ],
)
def test_same_verdict(
    geth: Dict[str, Any], erigon: Dict[str, Any], same: bool
) -> None:
    """Clients say the same only if they disagree with the same thing."""
    results = [result(0, 0, "bad") | geth, result(1, 0, "bad") | erigon]
    groups = group_failures(results)
    steps = next_steps(groups, results, ["geth", "erigon"], [], "")
    assert any("say the same" in text for text, _ in steps) == same


def test_clients_fail_on_different_blocks(
    screen: StringIO, out: Writer
) -> None:
    """Say what the spec expects of each client if that differs."""
    other = {"spec": "rejects block 2", "client": "accepts it", "detail": ""}
    group = group_failures([result(0, 0, "bad"), result(1, 0, "") | other])[0]
    write_group(out, group, ["geth", "erigon"], "abc", show_format=False)
    lines = screen.getvalue().splitlines()
    assert "├─ geth    rejects it" in lines
    assert "└─ erigon  accepts it · spec rejects block 2" in lines


def test_dead_worker_is_no_success(screen: StringIO, out: Writer) -> None:
    """Don't say that all is well if a test failed without a result."""
    passed = SimpleNamespace(consume_result=result(0, 0, None))
    client = SimpleNamespace(client_name="geth", version=lambda: "1.17")
    config = SimpleNamespace(
        fixture_consumers=[client],
        test_cases=[],
        getoption=lambda _: "",
    )
    for failed, agrees in (([], True), ([SimpleNamespace()], False)):
        reporter = SimpleNamespace(stats={"failed": failed})
        write_report(
            out,
            cast(TerminalReporter, reporter),
            [passed],
            len(failed),
            cast(pytest.Config, config),
        )
        assert ("geth agrees with the spec" in screen.getvalue()) == agrees
        screen.seek(0)
        screen.truncate()


def test_client_messages_are_complete(screen: StringIO, out: Writer) -> None:
    """Never shorten what a client says, as any part may be the reason."""
    lines = [f"hash 0x{HAVE}", "  at first", *map(str, range(50))]
    message = "\n".join(lines)
    group = group_failures([result(0, 0, message)])[0]
    write_group(out, group, ["geth"], "abc", show_format=False)
    write_crash(out, "geth", [result(0, 0, None) | {"crash": message}])
    written = [line.strip() for line in screen.getvalue().splitlines()]
    for line in lines:
        assert written.count(line.strip()) == 2


def test_stack_trace_is_left_out(screen: StringIO, out: Writer) -> None:
    """Leave out a stack trace after the message, and say so."""
    message = "bad hash\n   at A.B(C c) in d.cs:line 1\n   at E.F()\n"
    group = group_failures([result(0, 0, message)])[0]
    write_group(out, group, ["geth"], "abc", show_format=False)
    lines = [line.strip() for line in screen.getvalue().splitlines()]
    assert lines[-3:] == [
        "bad hash",
        "… stack trace left out, add -v to see it",
        "",
    ]


def test_clients_that_run_fewer_tests(screen: StringIO, out: Writer) -> None:
    """Don't say that a client agrees on tests that it didn't run."""
    results = [result(0, 0, None), result(0, 1, None), result(1, 0, None)]
    labels = ["geth", "evmone", "idle"]
    ((text, _),) = next_steps([], results, labels, [], "")
    assert (
        text == "geth and evmone agree with the spec on every test they ran."
    )
    write_clients(out, results, labels, ["", "", ""])
    assert "! idle    0 passed" in screen.getvalue()
