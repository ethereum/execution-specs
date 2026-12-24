"""Test the short progress output of `consume direct`."""

from io import StringIO
from pathlib import Path
from types import SimpleNamespace
from typing import Any, List, cast

import pytest
from _pytest.terminal import TerminalReporter

from ..direct import short_reporter
from ..direct.short_reporter import (
    ShortReporter,
    pytest_sessionstart,
)


class GethFixtureConsumer:
    """Stand in for geth."""

    client_name = "geth"
    binary = Path("a/evm")


class ErigonFixtureConsumer:
    """Stand in for Erigon."""

    client_name = "erigon"
    binary = Path("b/evm")


def session(
    pytestconfig: pytest.Config,
    screen: StringIO,
    consumers: List[Any],
    verbosity: int = 0,
    **config: Any,
) -> Any:
    """Create a session with pytest's own reporter and the given clients."""
    reporter = TerminalReporter(pytestconfig, screen)
    # Leave the real run's options alone.
    reporter.config = cast(
        pytest.Config,
        SimpleNamespace(
            get_verbosity=lambda: verbosity,
            getoption=lambda *_: None,
            option=SimpleNamespace(collectonly=False, verbose=verbosity),
            pluginmanager=SimpleNamespace(get_plugin=lambda _: reporter),
            fixture_consumers=consumers,
            fixtures_source=SimpleNamespace(
                release_page="", input_option="./fixtures"
            ),
            **config,
        ),
    )
    reporter._show_progress_info = False
    return SimpleNamespace(config=reporter.config, reporter=reporter)


def test_short_run(
    pytestconfig: pytest.Config, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Show one line on what runs, a line per client, and keep the files."""
    monkeypatch.setattr(
        short_reporter,
        "get_current_commit_hash_or_tag",
        lambda **_: "abc",
    )
    screen = StringIO()
    run = session(
        pytestconfig, screen, [GethFixtureConsumer(), ErigonFixtureConsumer()]
    )
    pytest_sessionstart(run)
    reporter = run.reporter
    assert isinstance(reporter, ShortReporter)

    ids = [
        f"{client}FixtureConsumer-tests/{file}.py::test_x"
        for client in ("Geth", "Erigon")
        for file in ("a", "b")
    ]
    reporter._session = cast(
        Any, SimpleNamespace(items=[SimpleNamespace(nodeid=i) for i in ids])
    )
    reporter.report_collect(final=True)
    for nodeid in ids:
        reporter.write_fspath_result(nodeid, ".")
    reporter.write_sep("-", "Log file: /logs/run.log")
    reporter.write_sep("-", "Generated html report: file:///fx/report.html")

    assert screen.getvalue() == (
        "2 tests on 2 clients · ./fixtures · specs abc\n"
        "\n"
        "geth    ..\n"
        "erigon  .."
    )
    assert reporter.files == {
        "log": "/logs/run.log",
        "report": "/fx/report.html",
    }


def test_same_client_twice(pytestconfig: pytest.Config) -> None:
    """Tell two builds of a client apart by their paths."""
    run = session(
        pytestconfig,
        StringIO(),
        [GethFixtureConsumer(), GethFixtureConsumer()],
    )
    pytest_sessionstart(run)
    assert run.reporter.client_by_id == {
        "GethFixtureConsumer0": "geth (a/evm)",
        "GethFixtureConsumer1": "geth (a/evm)",
    }


@pytest.mark.parametrize(
    "options",
    [
        pytest.param({"verbosity": 1}, id="verbose"),
        pytest.param({"workerinput": {}}, id="xdist_worker"),
    ],
)
def test_keep_pytest_reporter(
    pytestconfig: pytest.Config, options: Any
) -> None:
    """Leave pytest's reporter as it is when its output is needed."""
    run = session(pytestconfig, StringIO(), [GethFixtureConsumer()], **options)
    pytest_sessionstart(run)
    assert type(run.reporter) is TerminalReporter


def test_dead_worker_is_shown(pytestconfig: pytest.Config) -> None:
    """Show failures that the failure report knows nothing about."""
    screen = StringIO()
    run = session(pytestconfig, screen, [GethFixtureConsumer()])
    pytest_sessionstart(run)
    run.reporter.stats["failed"] = [
        SimpleNamespace(longreprtext="worker 'gw0' crashed"),
        SimpleNamespace(longreprtext="explained", consume_result={}),
    ]
    run.reporter.summary_failures()
    assert screen.getvalue() == "worker 'gw0' crashed\n"
