"""Fixtures for the return data buffer tests."""

import pytest
from execution_testing import Alloc, Bytecode, Op


@pytest.fixture
def prefill_size() -> int:
    """
    Return the size of the data `prefill_buffer_call` leaves in the buffer.

    It differs from zero and from every size the tests expect, so a buffer
    left stale shows.
    """
    return 32


@pytest.fixture
def prefill_buffer_call(pre: Alloc, prefill_size: int) -> Bytecode:
    """
    Return code that fills the return data buffer with `prefill_size` bytes.

    A test runs it first, so an operation that should empty the buffer but
    leaves it stale is caught.
    """
    prefiller = pre.deploy_contract(
        code=Op.RETURN(offset=0, size=prefill_size)
    )
    return Op.POP(Op.CALL(address=prefiller))
