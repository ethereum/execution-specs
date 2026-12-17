"""
Helper types, functions and classes for testing EIP-7702 Set Code Transaction.
"""

from enum import Enum, StrEnum, auto
from typing import Dict, NamedTuple

import pytest
from execution_testing import (
    Account,
    Address,
    Alloc,
    Bytecode,
    Bytes,
    Op,
)

from .spec import Spec


class AddressType(Enum):
    """
    Different types of addresses used to specify the type of authority that
    signs an authorization, and the type of address to which the authority
    authorizes to set the code to.
    """

    EMPTY_ACCOUNT = auto()
    EOA = auto()
    EOA_WITH_SET_CODE = auto()
    CONTRACT = auto()


class ChainIDType(Enum):
    """Different types of chain IDs used in the authorization list."""

    GENERIC = auto()
    CHAIN_SPECIFIC = auto()


OBSERVABLE_CODE = Op.SSTORE(0, 0xC0DE) + Op.MSTORE(0, 1) + Op.RETURN(0, 32)
"""
Code that writes storage and returns data, so running it shows. It halts
in a read-only context, where halting can look the same as not running
at all, so a test there passes code of its own.
"""


class CodeAt(StrEnum):
    """
    What a test puts at an address no live chain can put code at, such as
    a precompile's.
    """

    WITHOUT_CODE = auto()
    WITH_CODE = auto()
    WITH_DELEGATION = auto()
    """A designation naming an account with the code."""


def parametrize_code_at(subject: str) -> pytest.MarkDecorator:
    """
    Parametrize `<subject>_code` over every `CodeAt`, with ids that name
    the subject.
    """
    params = []
    for code_at in CodeAt:
        marks = []
        if code_at != CodeAt.WITHOUT_CODE:
            # Writing to the address needs a mutable pre-state.
            marks.append(pytest.mark.pre_alloc_mutable)
        params.append(
            pytest.param(code_at, id=f"{subject}_{code_at}", marks=marks)
        )
    return pytest.mark.parametrize(f"{subject}_code", params)


with_code_at_precompile = parametrize_code_at("precompile")
"""
Run a test with the precompile's account empty, holding code, and holding
a designation that names an account with that code.
"""


class PlacedCode(NamedTuple):
    """What `place_code_at` put at an address."""

    address: Address
    account: Account | None
    """The account the address holds, if anything was placed."""
    delegate: Address | None
    """The account a designation at the address names, if any."""

    @property
    def post(self) -> Dict[Address, Account]:
        """
        Expect the address to keep what was placed, or its balance and
        nonce when nothing was, as a live network's precompile may hold a
        balance.
        """
        if self.account is None:
            return {self.address: Account(nonce_change=0, balance_change=0)}
        return {self.address: self.account}

    @property
    def absent_from_bal(self) -> Dict[Address, None]:
        """Expect the designation at the address not to be followed."""
        if self.delegate is None:
            return {}
        return {self.delegate: None}


def place_code_at(
    pre: Alloc,
    address: Address,
    code_at: CodeAt,
    *,
    code: Bytecode = OBSERVABLE_CODE,
) -> PlacedCode:
    """
    Put nothing, `code`, or a designation naming an account with `code`
    at `address`, as `code_at` says.
    """
    if code_at == CodeAt.WITHOUT_CODE:
        return PlacedCode(address=address, account=None, delegate=None)
    placed: Bytecode | Bytes
    delegate: Address | None = None
    if code_at == CodeAt.WITH_CODE:
        placed = code
    elif code_at == CodeAt.WITH_DELEGATION:
        delegate = pre.deploy_contract(code=code)
        placed = Spec.delegation_designation(delegate)
    else:
        raise ValueError(f"unhandled code_at: {code_at}")
    pre[address] = Account(code=placed, nonce=1)
    return PlacedCode(
        address=address,
        account=Account(code=placed, nonce=1, balance=0, storage={}),
        delegate=delegate,
    )
