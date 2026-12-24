"""
Show a run's progress briefly.

One line says what runs, and each client gets its own progress. `-v` keeps
pytest's own reporter.
"""

import contextlib
import io
import re
from collections import Counter
from pathlib import Path
from typing import Any, Dict, Generator, List, Sequence, cast

import pytest
from _pytest.terminal import TerminalReporter

from execution_testing.client_clis import FixtureConsumerTool
from execution_testing.tools.utility.versioning import (
    get_current_commit_hash_or_tag,
)


def client_labels(consumers: Sequence[FixtureConsumerTool]) -> List[str]:
    """Name each client, adding its path if two share a name."""
    count = Counter(consumer.client_name for consumer in consumers)
    return [
        consumer.client_name
        if count[consumer.client_name] == 1
        else f"{consumer.client_name} ({consumer.binary})"
        for consumer in consumers
    ]


def _labels_by_id(
    consumers: Sequence[FixtureConsumerTool],
) -> Dict[str, str]:
    """Map the start of each test's node ID to its client's name."""
    names = [type(consumer).__name__ for consumer in consumers]
    seen: Counter[str] = Counter()
    labels = {}
    for name, label in zip(names, client_labels(consumers), strict=True):
        # pytest numbers parameters that would have the same ID.
        labels[f"{name}{seen[name]}" if names.count(name) > 1 else name] = (
            label
        )
        seen[name] += 1
    return labels


class ShortReporter(TerminalReporter):  # type: ignore[misc]
    """pytest's reporter, without what only matters when debugging consume."""

    showheader = False
    wrote_section = False
    files: Dict[str, str]
    client_by_id: Dict[str, str]

    def source(self) -> str:
        """Name the fixtures and the specs commit."""
        source = self.config.fixtures_source  # type: ignore[attr-defined]
        fixtures = source.release_page or source.input_option
        commit = get_current_commit_hash_or_tag(shorten_hash=True)
        return f"{fixtures} · specs {commit}"

    def _client(self, nodeid: str) -> str | None:
        return self.client_by_id.get(nodeid.partition("-")[0])

    def report_collect(self, final: bool = False) -> None:
        """Say what runs, in one line."""
        if (
            not final
            or self.verbosity < 0
            or self.stats.get("error")
            or not self._session
            or not self._session.items
        ):
            super().report_collect(final)
            return
        # Each client runs the same tests, though `-k` can pick single ones.
        tests = Counter(
            label
            for item in self._session.items
            if (label := self._client(item.nodeid))
        )
        count = max(tests.values(), default=0)
        where = f"{len(tests)} clients" if len(tests) > 1 else "".join(tests)
        plural = "" if count == 1 else "s"
        line = f"{count} test{plural} on {where} · {self.source()}"
        if self.isatty():
            self.rewrite(line, bold=True, erase=True)
            self.write("\n")
        else:
            self.write_line(line)

    def write_fspath_result(
        self, nodeid: str, res: str, **markup: Any
    ) -> None:
        """Start a line per client, not per test file."""
        label = self._client(nodeid)
        if label is None:
            super().write_fspath_result(nodeid, res, **markup)
            return
        if label != self.currentfspath:
            if self.currentfspath is not None and self._show_progress_info:
                self._write_progress_information_filling_space()
            self.currentfspath = label
            width = max(len(name) for name in self.client_by_id.values()) + 2
            self._tw.line()
            self._tw.write(f"{label:<{width}}")
        self._tw.write(res, flush=True, **markup)

    def write_sep(
        self,
        sep: str,
        title: str | None = None,
        fullwidth: int | None = None,
        **markup: bool,
    ) -> None:
        """Keep where files are for the end, instead of a line across."""
        match = re.fullmatch(
            r"(?:Log file|Generated html (report)): (?:file://)?(.+)",
            title or "",
        )
        if match:
            self.files["report" if match[1] else "log"] = match[2]
        else:
            self.wrote_section = True
            super().write_sep(sep, title, fullwidth, **markup)

    def summary_failures(self) -> None:
        """Show only what the failure report can't, like a dead worker."""
        for report in self.stats.get("failed", []):
            if not hasattr(report, "consume_result"):
                self.wrote_section = True
                self.write_line(report.longreprtext)


@pytest.hookimpl(tryfirst=True)
def pytest_sessionstart(session: pytest.Session) -> None:
    """Switch to the short reporter, unless full output is needed."""
    config = session.config
    reporter = config.pluginmanager.get_plugin("terminalreporter")
    if (
        config.get_verbosity() > 0
        or config.option.collectonly
        or hasattr(config, "workerinput")
        or type(reporter) is not TerminalReporter
    ):
        return
    # Other plugins, such as xdist, already hold on to this object. So change
    # how it behaves, instead of replacing it.
    reporter.__class__ = ShortReporter
    short = cast(ShortReporter, reporter)
    short.files = {}
    short.client_by_id = _labels_by_id(
        config.fixture_consumers  # type: ignore[attr-defined]
    )
    if short.verbosity >= 0 and config.getoption("numprocesses", None):
        # Only the workers know how many tests there are.
        short.write_line(short.source())


@pytest.hookimpl(hookwrapper=True, tryfirst=True)
def pytest_collection_modifyitems(
    config: pytest.Config,
) -> Generator[None, Any, None]:
    """Leave out what pytest-regex prints; the number of tests is shown."""
    if not isinstance(
        config.pluginmanager.get_plugin("terminalreporter"), ShortReporter
    ):
        yield
        return
    printed = io.StringIO()
    with contextlib.redirect_stdout(printed):
        yield
    for line in printed.getvalue().splitlines():
        if not line.startswith(" pytest-regex selected"):
            print(line)


def shorten_path(path: str) -> str:
    """Return the path as seen from here, if it is below."""
    if Path(path).is_relative_to(Path.cwd()):
        return str(Path(path).relative_to(Path.cwd()))
    return path
