"""
Top level is a property of entries: an entry reached by a jump from a
top-level entry is top-level, and no top-level entry may contain a
RETURNSUB. Code shared between top-level entries and called ones is
otherwise unconstrained.
"""

import pytest
from execution_testing import (
    Account,
    Alloc,
    Initcode,
    StateTestFiller,
    Transaction,
    compute_create_address,
)

from .helpers import TX_GAS_LIMIT, magic
from .spec import ref_spec_8337, relocate

REFERENCE_SPEC_GIT_PATH = ref_spec_8337.git_path
REFERENCE_SPEC_VERSION = ref_spec_8337.version

pytestmark = pytest.mark.valid_from("EIP8337")

# Written for code at position 0; PUSH1 destinations are relocated behind
# the header, like the vectors in ``spec.py``.
CASES = [
    # A revert block reached from the top level (by JUMPI) and from a
    # called subroutine (by JUMP): it contains no RETURNSUB, so it is
    # valid however it is reached.
    #   CALLDATASIZE PUSH1 rev JUMPI  PUSH1 sub CALLSUB  STOP
    #   sub: CALLDEST PUSH1 rev JUMP    rev: CALLDEST PUSH0 DUP1 REVERT
    (
        "shared_revert_block_top_level_and_called",
        "36600C576008BC00BB600C56BB5F80FD",
        True,
    ),
    # A subroutine entered by JUMP from the top level and by CALLSUB: it
    # contains a RETURNSUB, which the top-level entry could reach with an
    # empty return stack.
    #   CALLDATASIZE PUSH1 sub JUMPI  PUSH1 sub CALLSUB  STOP
    #   sub: CALLDEST RETURNSUB
    (
        "entered_top_level_and_called_with_returnsub",
        "366008576008BC00BBBF",
        False,
    ),
    # f is called; f jumps to g; g returns: g is called through f.
    ("called_chain_tail_call", "6004BC00BB600856BBBF", True),
    # The top level jumps to f; f jumps to g; g returns: top-level all the way.
    ("top_level_chain", "600356BB600756BBBF", False),
    # A longer top-level chain: the top level jumps to a, a jumps to b, b
    # jumps to c, c stops. Top level must propagate across three jump
    # links; none of the entries returns, so the code is valid.
    #   PUSH1 a JUMP  a: CALLDEST PUSH1 b JUMP
    #   b: CALLDEST PUSH1 c JUMP  c: CALLDEST STOP
    ("top_level_chain_three_links_stop", "600356BB600756BB600B56BB00", True),
    # The same chain ending in a RETURNSUB at the third entry: top level
    # must reach c to see that a top-level entry returns, so the code is
    # invalid.
    #   ... c: CALLDEST RETURNSUB
    (
        "top_level_chain_three_links_returnsub",
        "600356BB600756BB600B56BBBF",
        False,
    ),
]


@pytest.mark.parametrize(
    "body_hex,valid",
    [pytest.param(body, valid, id=name) for name, body, valid in CASES],
)
def test_top_level(
    state_test: StateTestFiller,
    pre: Alloc,
    body_hex: str,
    valid: bool,
) -> None:
    """
    Deploy each case behind the MAGIC header; the account exists iff the
    code is valid.
    """
    code = magic(relocate(body_hex))
    sender = pre.fund_eoa()
    tx = Transaction(
        sender=sender,
        to=None,
        data=Initcode(deploy_code=code),
        gas_limit=TX_GAS_LIMIT,
    )
    created = compute_create_address(address=sender, nonce=0)
    post = {created: Account(code=code) if valid else Account.NONEXISTENT}
    state_test(pre=pre, post=post, tx=tx)
