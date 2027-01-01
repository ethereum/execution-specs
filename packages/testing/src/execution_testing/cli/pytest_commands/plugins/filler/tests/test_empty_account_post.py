"""
Test that `fill` tells an empty account from no account in a post-state.

Before EIP-161 a call creates its recipient, so the account exists with
nothing in it; from EIP-161 on the same call leaves no account.
"""

import textwrap

import pytest

TEST_MODULE_DIR = "tests/frontier/dummy_test_module"

MODULE_TEMPLATE = textwrap.dedent(
    """\
    import pytest

    from execution_testing import (
        Account,
        Alloc,
        StateTestFiller,
        Transaction,
    )

    @pytest.mark.valid_at("{fork}")
    def test_case(state_test: StateTestFiller, pre: Alloc) -> None:
        recipient = pre.fund_eoa(amount=0)
        tx = Transaction(to=recipient, sender=pre.fund_eoa())
        state_test(pre=pre, post={{recipient: Account.{expectation}}}, tx=tx)
    """
)


FIXTURE_FORMATS = pytest.mark.parametrize(
    "fixture_format", ["state_test", "blockchain_test"]
)


def fill(
    pytester: pytest.Pytester,
    fork: str,
    fixture_format: str,
    expectation: str = "NONEXISTENT",
) -> pytest.RunResult:
    """
    Fill a call to an account that does not exist, with `expectation` as the
    `Account` attribute the post-state expects of it.
    """
    module_dir = pytester.path / TEST_MODULE_DIR
    module_dir.mkdir(parents=True)
    module = module_dir / "test_dummy.py"
    module.write_text(
        MODULE_TEMPLATE.format(fork=fork, expectation=expectation)
    )
    pytester.copy_example(
        name="src/execution_testing/cli/pytest_commands/pytest_ini_files/pytest-fill.ini"
    )
    return pytester.runpytest(
        "-c",
        "pytest-fill.ini",
        "--fork",
        fork,
        "-m",
        fixture_format,
        "--no-html",
        "--output",
        "fixtures",
        str(module.relative_to(pytester.path)),
    )


@FIXTURE_FORMATS
def test_empty_account_fails_an_expectation_of_none(
    pytester: pytest.Pytester, fixture_format: str
) -> None:
    """Before EIP-161 the recipient is left empty, which is not absent."""
    result = fill(pytester, "Homestead", fixture_format)
    result.assert_outcomes(passed=0, failed=1)
    result.stdout.fnmatch_lines(["*UnexpectedAccountError*"])


@FIXTURE_FORMATS
def test_absent_account_meets_an_expectation_of_none(
    pytester: pytest.Pytester, fixture_format: str
) -> None:
    """From EIP-161 on the touched empty recipient is removed."""
    result = fill(pytester, "SpuriousDragon", fixture_format)
    result.assert_outcomes(passed=1, failed=0)


@FIXTURE_FORMATS
def test_empty_account_meets_an_expectation_of_empty(
    pytester: pytest.Pytester, fixture_format: str
) -> None:
    """Before EIP-161 the recipient is left empty, as `EMPTY` expects."""
    result = fill(pytester, "Homestead", fixture_format, "EMPTY")
    result.assert_outcomes(passed=1, failed=0)


@FIXTURE_FORMATS
def test_absent_account_fails_an_expectation_of_empty(
    pytester: pytest.Pytester, fixture_format: str
) -> None:
    """From EIP-161 on the recipient is removed, which is not empty."""
    result = fill(pytester, "SpuriousDragon", fixture_format, "EMPTY")
    result.assert_outcomes(passed=0, failed=1)
    result.stdout.fnmatch_lines(["*MissingAccountError*"])
