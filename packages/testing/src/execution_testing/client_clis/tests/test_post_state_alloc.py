"""Test suite for the post-state ``ClientBackend`` reads over RPC."""

from typing import Any, Type

import pytest

from execution_testing.base_types import Address
from execution_testing.client_clis import ClientBackend
from execution_testing.test_types import Account, Alloc, EmptyPostStateContext

ADDRESS = Address(0x0A)


class StubEthRPC:
    """Answer every account query with one canned account."""

    def __init__(self, account: Account) -> None:
        self.account = account

    def get_alloc(self, alloc: Alloc, **_kwargs: Any) -> Alloc:
        """Return the canned account for each queried address."""
        return Alloc(dict.fromkeys(alloc.root, self.account))


@pytest.mark.parametrize(
    "expected,got,expected_exception_type",
    [
        pytest.param(
            Account.NONEXISTENT, Account(), None, id="absent_reads_as_empty"
        ),
        pytest.param(
            Account.NONEXISTENT,
            Account(balance=1),
            Alloc.UnexpectedAccountError,
            id="absent_expected_but_funded",
        ),
        pytest.param(
            Account.NONEXISTENT,
            Account(nonce=1),
            Alloc.UnexpectedAccountError,
            id="absent_expected_but_has_nonce",
        ),
        pytest.param(
            Account.NONEXISTENT,
            Account(code=b"\x00"),
            Alloc.UnexpectedAccountError,
            id="absent_expected_but_has_code",
        ),
        pytest.param(
            Account(balance=0), Account(), None, id="empty_expected_and_read"
        ),
    ],
)
def test_post_state_read_over_rpc(
    expected: Account | None,
    got: Account,
    expected_exception_type: Type[Exception] | None,
) -> None:
    """
    The RPC reports an account that does not exist as an empty one, so an
    empty account satisfies an expectation that none exists.
    """
    # ``__new__`` skips ``__init__``: the stub needs no live client.
    backend = ClientBackend.__new__(ClientBackend)
    backend.eth_rpc = StubEthRPC(got)  # type: ignore[assignment]
    post = Alloc({ADDRESS: expected})
    got_alloc = backend.get_post_state_alloc(post)
    if expected_exception_type is None:
        post.verify_post_alloc(
            pre_alloc=Alloc(),
            got_alloc=got_alloc,
            context=EmptyPostStateContext(),
        )
    else:
        with pytest.raises(expected_exception_type):
            post.verify_post_alloc(
                pre_alloc=Alloc(),
                got_alloc=got_alloc,
                context=EmptyPostStateContext(),
            )
