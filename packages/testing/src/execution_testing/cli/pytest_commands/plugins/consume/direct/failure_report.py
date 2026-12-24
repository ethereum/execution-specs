"""
Show how clients disagree with the spec, briefly.

Each failed test is shown once, with the spec's and every client's verdict
side by side. `-v` skips this report and shows pytest's full output instead.
"""

import json
import re
import textwrap
from collections import Counter
from functools import lru_cache
from pathlib import Path
from typing import Any, Dict, Generator, List, Sequence, Tuple, cast

import click
import pytest
from _pytest.terminal import TerminalReporter

from execution_testing.cli.pytest_commands.plugins.consume.direct.short_reporter import (  # noqa: E501
    ShortReporter,
    client_labels,
    shorten_path,
)
from execution_testing.client_clis import (
    FixtureConsumerTool,
    FixtureFailedError,
)
from execution_testing.fixtures import BaseFixture
from execution_testing.fixtures.consume import TestCaseBase
from execution_testing.tools.utility.versioning import (
    get_current_commit_hash_or_tag,
)

MAX_TESTS_SHOWN = 10
HASH = re.compile(r"\b(?:0x)?([0-9a-fA-F]{64})\b")

Result = Dict[str, Any]
"""What one client made of one test."""


# What happened: runs next to the test, in the xdist worker if there is one.


@lru_cache(maxsize=1)
def _load_fixtures(path: Path) -> Dict[str, Any]:
    return json.loads(path.read_text())


def _exceptions(expected: str) -> str:
    names = [name.rsplit(".", 1)[-1] for name in expected.split("|")]
    return " or ".join(names)


def _other_hash(reason: str, expected: str | None) -> str | None:
    """Return the client's hash if `reason` compares it to the expected one."""
    if not expected:
        return None
    hashes = {found.lower() for found in HASH.findall(reason)}
    expected = expected.lower().removeprefix("0x")
    others = hashes - {expected}
    return others.pop() if expected in hashes and len(others) == 1 else None


def compare(
    fixture: Dict[str, Any], failure: FixtureFailedError
) -> Dict[str, str]:
    """
    Put the spec's verdict and the client's side by side.

    Only claim what the fixture and the client's answer show. When they don't
    say enough, quote the client as is.
    """
    reason = failure.reason
    if "blocks" in fixture:
        blocks = fixture["blocks"]
        expected = {
            index: block["expectException"]
            for index, block in enumerate(blocks)
            if block.get("expectException")
        }
        item, end = "block", fixture.get("lastblockhash")
        many = len(blocks) > 1
    else:
        post: Dict[str, Any] = next(
            iter(fixture.get("post", {}).values()), [{}]
        )[0]
        exception = post.get("expectException")
        expected = {0: exception} if exception else {}
        item, end = "transaction", post.get("hash")
        many = False

    def name(index: int) -> str:
        if many:
            return f"block {index + 1} of {len(blocks)}"
        return f"the {item}"

    rejected = {r["index"]: r["error"] for r in failure.rejections or []}
    for index, error in sorted(rejected.items()):
        if index not in expected:
            return {
                "spec": f"accepts {name(index)}",
                "agree": "accepts it",
                "client": "rejects it",
                "detail": error,
            }

    client_end = _other_hash(reason, end)
    for index, exception in sorted(expected.items()):
        if failure.rejections is None or index in rejected:
            continue
        # The client may have stopped early, so look for a sign that it went
        # past this block before saying that it accepted it.
        if exception in reason or client_end:
            return {
                "spec": f"rejects {name(index)}: {_exceptions(exception)}",
                "agree": "rejects it",
                "client": "accepts it",
                "detail": reason,
            }

    if client_end and end:
        what = "block" if item == "block" else "state"
        end = end.lower().removeprefix("0x")
        if end[:6] != client_end[:6]:  # Otherwise, show where they differ.
            end, client_end = f"{end[:6]}…", f"{client_end[:6]}…"
        return {
            "spec": f"ends on {what} {end}",
            "agree": "agrees",
            "client": f"ends on {what} {client_end}",
            "detail": reason,
        }

    if expected:
        index = min(expected)
        spec = f"rejects {name(index)}: {_exceptions(expected[index])}"
    else:
        spec = f"accepts all {len(blocks)} blocks" if many else ""
    return {
        "spec": spec or f"accepts the {item}",
        "agree": "agrees",
        "client": "disagrees",
        "detail": reason,
    }


def _test_case(item: pytest.Function) -> TestCaseBase:
    return cast(TestCaseBase, item.funcargs["test_case"])


def _explain(item: pytest.Function, error: BaseException) -> Dict[str, Any]:
    """Say why a test failed. Only called for failures, as it reads files."""
    if not isinstance(error, FixtureFailedError):
        return {"crash": str(error).strip() or type(error).__name__}
    fixture_path = cast(Path, item.funcargs["fixture_path"])
    fixture = _load_fixtures(fixture_path)[_test_case(item).id]
    info = fixture.get("_info", {})
    return {
        **compare(fixture, error),
        "description": (info.get("description") or "").removeprefix(
            "Test class documentation:"
        ),
        "url": info.get("url") or "",
        "reference": info.get("reference-spec") or "",
    }


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_makereport(
    item: pytest.Function, call: pytest.CallInfo[None]
) -> Generator[None, Any, None]:
    """
    Note which client ran which test, and explain failures.

    The note is made of plain values, so that xdist can send it.
    """
    outcome = yield
    if call.when != "call" or "fixture_consumer" not in item.funcargs:
        return
    report = outcome.get_result()
    test_case = _test_case(item)
    consumers = item.config.fixture_consumers  # type: ignore[attr-defined]
    report.consume_result = {
        "consumer": consumers.index(item.funcargs["fixture_consumer"]),
        "test": test_case.id,
        "format": test_case.format.format_name,
    }
    if report.failed and call.excinfo is not None:
        report.consume_result |= _explain(item, call.excinfo.value)


# What the user sees: runs once, at the end.


def parameters(test_id: str) -> List[str]:
    """Return the parameters in a test ID, as `name=value` where clear."""
    _, _, inside = test_id.partition("[")
    formats = {*BaseFixture.formats, "blockchain_test_from_state_test"}
    return [
        re.sub(
            r"^(fork)_|_(?=(?:True|False|\d+)$)|_[A-Z]\w*\.(?=\w+$)",
            lambda match: f"{match[1] or ''}=",
            part,
        )
        for part in inside.removesuffix("]").split("-")
        if part and part not in formats
    ]


def _message(detail: str) -> List[str]:
    """Return all that the client said, except for a stack trace at the end."""
    message = re.sub(r"(\n\s+at \S.*)+\s*$", "", detail)
    trace = ["… stack trace left out, add -v to see it"]
    return message.splitlines() + (trace if message != detail else [])


def _cause(result: Result) -> str:
    """Return what went wrong, without the values that differ per case."""
    if "crash" in result:
        return "crash"
    if "spec" not in result:
        return ""
    text = "\n".join(result[key] for key in ("spec", "client", "detail"))
    return re.sub(r"\b(0x)?[0-9a-fA-F]{6,}\b…?|\d+", "#", text)


def group_failures(results: List[Result]) -> List[List[Dict[int, Result]]]:
    """
    Group failed tests that share a cause.

    Each group lists its cases, each with the result of every client. Cases
    share a group if they come from the same test function and every client
    failed them for the same reason.
    """
    cases: Dict[str, Dict[int, Result]] = {}
    for result in results:
        cases.setdefault(result["test"], {})[result["consumer"]] = result
    groups: Dict[Tuple, List[Dict[int, Result]]] = {}
    for test_id, case in cases.items():
        if any("spec" in result for result in case.values()):
            causes = tuple((c, _cause(r)) for c, r in sorted(case.items()))
            key = (test_id.partition("[")[0], causes)
            groups.setdefault(key, []).append(case)
    return list(groups.values())


def _location(url: str, commit: str) -> Tuple[str, str]:
    """
    Return the test's `file:line`, and its web address if that is safer.

    The line only fits the local file if the fixture was filled from the
    checked out commit.
    """
    match = re.search(r"/(?:blob|tree)/([^/]+)/([^#]+)#L(\d+)", url)
    if not match:
        return url, ""
    ref, path, line = match.groups()
    return f"{path}:{line}", "" if ref == commit else url


class Writer:
    """Write to the terminal: colors and links only where they work."""

    def __init__(self, reporter: TerminalReporter):
        """Check what the terminal can do."""
        self.reporter = reporter
        self.is_terminal = reporter.isatty and reporter._tw.hasmarkup
        # Don't wrap what a script or an agent reads.
        self.width = reporter._tw.fullwidth if self.is_terminal else 0

    def line(self, text: str = "") -> None:
        """Write one line."""
        self.reporter.write_line(text)

    def style(self, text: str, **style: Any) -> str:
        """Color `text`, unless the terminal or the user turned that off."""
        colored = self.reporter._tw.hasmarkup and text and style
        return click.style(text, **style) if colored else text

    def link(self, text: str, url: str) -> str:
        """Make `text` clickable, or add the address if it can't be."""
        styled = self.style(text, fg="blue", underline=True)
        if not url:
            return styled
        if self.is_terminal:
            return f"\x1b]8;;{url}\x1b\\{styled}\x1b]8;;\x1b\\"
        return f"{styled} {url}"

    def wrap(self, line: str, indent: int) -> List[str]:
        """Break a long line where the terminal would."""
        if not self.width:
            return [line]
        return textwrap.wrap(line, max(self.width - indent, 40)) or [""]


def write_group(
    out: Writer,
    group: List[Dict[int, Result]],
    labels: List[str],
    commit: str,
    show_format: bool,
) -> None:
    """Write one failed test: what it is, then who says what."""
    case = group[0]
    failure = next(r for r in case.values() if "spec" in r)
    name = failure["test"].partition("[")[0].rpartition("::")[2]
    cases = f"  {len(group)} cases" if len(group) > 1 else ""
    dim = {"dim": True}
    bar = out.style("│", **dim)

    out.line(
        out.style("✗ ", fg="red", bold=True)
        + out.style(name, bold=True)
        + out.style(cases, **dim)
    )
    summary = " ".join(failure["description"].strip().split("\n\n")[0].split())
    if summary:
        for i, line in enumerate(out.wrap(summary, 4)):
            mark = " " if i else out.style("i", bold=True)
            out.line(f"{bar} {mark} {out.style(line, **dim)}")
    settings = parameters(failure["test"])
    if show_format:
        settings.append(f"format={failure['format']}")
    if settings:
        first = "e.g. " if cases else ""
        out.line(f"{bar} {out.style('≡', **dim)} {first}{'  '.join(settings)}")
    if failure["url"]:
        place, url = _location(failure["url"], commit)
        folder, slash, file = place.rpartition("/")
        out.line(
            f"{bar} "
            + out.style(f"↗ {folder}{slash}", fg="blue")
            + out.link(file, url)
        )
    out.line(bar)

    width = max(len(label) for label in (*labels, "spec")) + 2
    eip = re.search(r"eip-(\d+)", failure["reference"])
    spec = out.style(failure["spec"], fg="green")
    if eip:
        spec += " · " + out.link(f"↗ EIP-{eip[1]}", failure["reference"])
    out.line(out.style(f"├─ {'spec':<{width}}", **dim) + spec)
    for position, (consumer, result) in enumerate(sorted(case.items()), 1):
        last = position == len(case)
        if "crash" in result:
            verdict = out.style("couldn't run", fg="yellow")
        elif "spec" in result:
            verdict = out.style(result["client"], fg="red", bold=True)
            clear = result["client"] != "disagrees"
            if clear and result["spec"] != failure["spec"]:
                verdict += " · spec " + out.style(result["spec"], fg="green")
        else:
            verdict = out.style(failure["agree"], fg="green")
        branch = "└─" if last else "├─"
        out.line(
            out.style(f"{branch} {labels[consumer]:<{width}}", **dim) + verdict
        )
        indent = " " * (width + 2)
        for detail in _message(result.get("detail", "")):
            for line in out.wrap(detail, width + 3):
                out.line(
                    out.style(f"{' ' if last else '│'}{indent}{line}", **dim)
                )
    out.line()


def write_crash(out: Writer, label: str, crashes: List[Result]) -> None:
    """Write how a client crashed, as there is no verdict to compare."""
    out.line(
        out.style("! ", fg="yellow", bold=True)
        + out.style(f"{label} couldn't run {crashes[0]['test']}", bold=True)
    )
    for line in crashes[0]["crash"].splitlines():
        out.line(out.style(f"  {line}", dim=True))
    if len(crashes) > 1:
        out.line(f"  … and {len(crashes) - 1} more. Add -v to see them all.")
    out.line()


def write_clients(
    out: Writer,
    results: List[Result],
    labels: List[str],
    versions: List[str],
) -> None:
    """Write one line per client."""
    rows = []
    for consumer in range(len(labels)):
        own = [r for r in results if r["consumer"] == consumer]
        failed = sum("spec" in r for r in own)
        crashed = sum("crash" in r for r in own)
        rows.append((len(own) - failed - crashed, failed, crashed))
    columns = [
        [f"{row[i]} {word}" if row[i] or i == 0 else "" for row in rows]
        for i, word in enumerate(("passed", "failed", "couldn't run"))
    ]
    widths = [max(map(len, column)) for column in columns]
    name_width = max(map(len, labels)) + 2
    styles: List[Dict[str, Any]] = [
        {},
        {"fg": "red", "bold": True},
        {"fg": "yellow"},
    ]
    for i, (passed, failed, crashed) in enumerate(rows):
        if failed:
            mark = out.style("✗ ", fg="red", bold=True)
        elif crashed or not passed:
            mark = out.style("! ", fg="yellow", bold=True)
        else:
            mark = out.style("✓ ", fg="green")
        cells = [
            out.style(f"{column[i]:<{width}}", **style)
            for column, width, style in zip(
                columns, widths, styles, strict=True
            )
            if width
        ]
        out.line(
            mark
            + out.style(f"{labels[i]:<{name_width}}", bold=True)
            + "".join(f"{cell}  " for cell in cells)
            + out.style(versions[i], dim=True)
        )


def _verdict(result: Result) -> Tuple[str | None, ...]:
    """Return what to compare to tell if clients say the same."""
    client = result.get("client")
    # "disagrees" alone doesn't say about what.
    detail = result["detail"] if client == "disagrees" else ""
    return result.get("spec"), client, detail


def next_steps(
    groups: List[List[Dict[int, Result]]],
    results: List[Result],
    labels: List[str],
    all_test_ids: Sequence[str],
    keyword: str,
) -> List[Tuple[str, str]]:
    """Suggest what to do next, as text and what to add to the command."""
    bad = {r["consumer"] for r in results if {"spec", "crash"} & r.keys()}
    if not bad:
        ran = Counter(result["consumer"] for result in results)
        names = [labels[consumer] for consumer in sorted(ran)]
        who = " and ".join(names) + (" agrees" if len(ran) == 1 else " agree")
        if len(ran) == len(labels) > 1:
            who = "Everyone agrees"
        count = max(ran.values())
        tests = f"all {count} tests" if count > 1 else "this test"
        if len(set(ran.values())) > 1:  # Not every client runs every format.
            tests = "every test they ran"
        return [(f"{who} with the spec on {tests}.", "")]
    steps = []
    shared = [
        group
        for group in groups
        if len(labels) > 1
        and len(group[0]) == len(labels)
        and len({_verdict(result) for result in group[0].values()}) == 1
    ]
    if shared:
        those = "the test is" if len(shared) == 1 else "the tests are"
        what = "" if len(shared) == len(groups) else f" on {len(shared)} tests"
        if what and len(shared) == 1:
            test = next(iter(shared[0][0].values()))["test"]
            what = " on " + test.partition("[")[0].rpartition("::")[2]
        who = "Both clients" if len(labels) == 2 else "All clients"
        steps.append(
            (
                f"{who} say the same{what}, so {those} a good place to start.",
                "",
            )
        )
    if groups:
        test_id = next(iter(groups[0][0].values()))["test"]
        name = test_id.partition("[")[0].rpartition("::")[2]
        if name != keyword:
            count = sum(name in test_id for test_id in all_test_ids)
            what = f"all {count} cases of " if count > 1 else ""
            which = "this test" if len(groups) == 1 else "the first one"
            steps.append((f"Run {what}{which}: add ", f"-k {name}"))
    who = labels[bad.pop()] if len(bad) == 1 else "the clients"
    was = "were" if who == "the clients" else "was"
    steps.append((f"See what {who} {was} doing: add ", "-v"))
    return steps


def _version(consumer: FixtureConsumerTool) -> str:
    try:
        lines = consumer.version().splitlines()
    except Exception:
        return ""  # Not worth failing a finished run for.
    if not lines:
        return ""
    number = re.search(r"\bv?\d+\.\d+\S*", lines[0])
    return number[0] if number else lines[0]


@pytest.hookimpl(hookwrapper=True, tryfirst=True)
def pytest_terminal_summary(
    terminalreporter: TerminalReporter, exitstatus: int, config: pytest.Config
) -> Generator[None, Any, None]:
    """Replace pytest's failure output with the short report, unless `-v`."""
    stats = terminalreporter.stats
    ran = [
        report
        for key in ("passed", "failed")
        for report in stats.get(key, [])
        if hasattr(report, "consume_result")
    ]
    yield
    if not isinstance(terminalreporter, ShortReporter):
        return
    out = Writer(terminalreporter)
    if terminalreporter.wrote_section or config.getoption(
        "numprocesses", None
    ):
        out.line()
    if ran:
        write_report(out, terminalreporter, ran, exitstatus, config)
    for kind, path in terminalreporter.files.items():
        text = shorten_path(path)
        if out.is_terminal:
            text = out.link(text, Path(path).as_uri())
        out.line(out.style(f"{kind:<8}", dim=True) + text)


def write_report(
    out: Writer,
    terminalreporter: TerminalReporter,
    ran: List[Any],
    exitstatus: int,
    config: pytest.Config,
) -> None:
    """Write why tests failed, how each client did and what to do next."""
    stats = terminalreporter.stats
    results = [report.consume_result for report in ran]
    consumers = config.fixture_consumers  # type: ignore[attr-defined]
    labels = client_labels(consumers)
    groups: List[List[Dict[int, Result]]] = []
    test_ids: List[str] = []
    if stats.get("failed"):
        groups = group_failures(results)
        test_ids = [
            test_case.id
            for test_case in config.test_cases  # type: ignore[attr-defined]
            if test_case.format in config.supported_fixture_formats  # type: ignore[attr-defined]
        ]
        commit = get_current_commit_hash_or_tag()
        show_format = len({result["format"] for result in results}) > 1
        for group in groups[:MAX_TESTS_SHOWN]:
            write_group(out, group, labels, commit, show_format)
        hidden = sum(len(group) for group in groups[MAX_TESTS_SHOWN:])
        if hidden:
            out.line(
                f"… and {hidden} more tests failed. Add -v to see them all.\n"
            )
        for i, label in enumerate(labels):
            crashes = [
                r for r in results if r["consumer"] == i and "crash" in r
            ]
            if crashes:
                write_crash(out, label, crashes)
    write_clients(out, results, labels, [_version(c) for c in consumers])
    out.line()
    if exitstatus and not any({"spec", "crash"} & r.keys() for r in results):
        return  # Something else went wrong, so don't say that all is well.
    keyword = config.getoption("keyword")
    for text, option in next_steps(groups, results, labels, test_ids, keyword):
        out.line(
            out.style("→ ", fg="yellow", bold=True)
            + text
            + out.style(option, bold=True)
        )
    out.line()
