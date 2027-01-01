"""Test suite for test spec submodules of the `ethereum_test` module."""

from typing import Type

import pytest

from execution_testing.base_types import Storage
from execution_testing.test_types import Account, Alloc, EmptyPostStateContext


@pytest.fixture()
def post(request: pytest.FixtureRequest) -> Alloc:
    """
    Post state: Set from the test's indirectly parametrized `post` parameter.
    """
    return Alloc.model_validate(request.param)


@pytest.fixture()
def alloc(request: pytest.FixtureRequest) -> Alloc:
    """
    Alloc state: Set from the test's indirectly parametrized `alloc` parameter.
    """
    return Alloc.model_validate(request.param)


@pytest.mark.parametrize(
    ["post", "alloc", "expected_exception_type"],
    [
        # Account should not exist but contained in alloc
        (
            {
                "0x0000000000000000000000000000000000000000": (  # noqa: E501
                    Account.NONEXISTENT
                )
            },
            {
                "0x0000000000000000000000000000000000000000": {
                    "nonce": "1",
                    "code": "0x123",
                    "balance": "1",
                    "storage": {0: 1},
                }
            },
            Alloc.UnexpectedAccountError,
        ),
        # Account should not exist but contained in alloc
        (
            {
                "0x0000000000000000000000000000000000000000": (  # noqa: E501
                    Account.NONEXISTENT
                )
            },
            {"0x0000000000000000000000000000000000000000": {"nonce": "1"}},
            Alloc.UnexpectedAccountError,
        ),
        # Account should not exist but contained in alloc
        (
            {
                "0x0000000000000000000000000000000000000001": (  # noqa: E501
                    Account.NONEXISTENT
                )
            },
            {"0x0000000000000000000000000000000000000001": {"balance": "1"}},
            Alloc.UnexpectedAccountError,
        ),
        # Account should not exist but contained in alloc
        (
            {
                "0x000000000000000000000000000000000000000a": (  # noqa: E501
                    Account.NONEXISTENT
                )
            },
            {"0x000000000000000000000000000000000000000A": {"code": "0x00"}},
            Alloc.UnexpectedAccountError,
        ),
        # Account should not exist but is in alloc with nothing in it
        (
            {
                "0x000000000000000000000000000000000000000a": (  # noqa: E501
                    Account.NONEXISTENT
                )
            },
            {"0x000000000000000000000000000000000000000A": {}},
            Alloc.UnexpectedAccountError,
        ),
        # Account should not exist and is not in alloc
        (
            {
                "0x000000000000000000000000000000000000000a": (  # noqa: E501
                    Account.NONEXISTENT
                )
            },
            {"0x000000000000000000000000000000000000000B": {}},
            None,
        ),
        # Account should exist but not in alloc
        (
            {"0x000000000000000000000000000000000000000A": Account()},
            {
                "0x000000000000000000000000000000000000000B": {
                    "nonce": "1",
                    "code": "0x123",
                    "balance": "1",
                    "storage": {0: 1},
                }
            },
            Alloc.MissingAccountError,
        ),
        # Account should exist and contained in alloc, but don't care about
        # values
        (
            {"0x0000000000000000000000000000000000000001": Account()},
            {
                "0x0000000000000000000000000000000000000001": {
                    "nonce": "1",
                    "code": "0x123",
                    "balance": "1",
                    "storage": {0: 1},
                }
            },
            None,
        ),
        # Account should exist and contained in alloc, single incorrect value
        (
            {"0x0000000000000000000000000000000000000001": Account(nonce=0)},
            {
                "0x0000000000000000000000000000000000000001": {
                    "nonce": "1",
                    "code": "0x123",
                    "balance": "1",
                    "storage": {0: 1},
                }
            },
            Account.NonceMismatchError,
        ),
        # Account should be empty and is in alloc with nothing in it
        (
            {"0x000000000000000000000000000000000000000a": Account.EMPTY},
            {"0x000000000000000000000000000000000000000A": {}},
            None,
        ),
        # Account should be empty but is not in alloc
        (
            {"0x000000000000000000000000000000000000000a": Account.EMPTY},
            {"0x000000000000000000000000000000000000000B": {}},
            Alloc.MissingAccountError,
        ),
        # Account should be empty but has a nonce
        (
            {"0x000000000000000000000000000000000000000a": Account.EMPTY},
            {"0x000000000000000000000000000000000000000A": {"nonce": "1"}},
            Account.NonceMismatchError,
        ),
        # Account should be empty but has a balance
        (
            {"0x000000000000000000000000000000000000000a": Account.EMPTY},
            {"0x000000000000000000000000000000000000000A": {"balance": "1"}},
            Account.BalanceMismatchError,
        ),
        # Account should be empty but has code
        (
            {"0x000000000000000000000000000000000000000a": Account.EMPTY},
            {"0x000000000000000000000000000000000000000A": {"code": "0x00"}},
            Account.CodeMismatchError,
        ),
        # Account should be empty but has storage
        (
            {"0x000000000000000000000000000000000000000a": Account.EMPTY},
            {
                "0x000000000000000000000000000000000000000A": {
                    "storage": {0: 1}
                }
            },
            Storage.KeyValueMismatchError,
        ),
    ],
    indirect=["post", "alloc"],
)
def test_verify_post_alloc(
    post: Alloc, alloc: Alloc, expected_exception_type: Type[Exception] | None
) -> None:
    """Test `verify_post_alloc` method of `Alloc`."""
    if expected_exception_type is None:
        post.verify_post_alloc(
            pre_alloc=Alloc(), got_alloc=alloc, context=EmptyPostStateContext()
        )
    else:
        with pytest.raises(expected_exception_type) as _:
            post.verify_post_alloc(
                pre_alloc=Alloc(),
                got_alloc=alloc,
                context=EmptyPostStateContext(),
            )
