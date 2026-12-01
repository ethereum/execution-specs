"""
The transaction the top frame properties set up and run.

One sender, one recipient and one delegate, at fixed addresses, with the
recipient in each state the framework prices a top frame for.
"""

from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Set, Tuple

from ethereum_types.numeric import Uint
from execution_testing import AuthorizationTuple, Op, RecipientType
from execution_testing.forks import Fork

from ethereum.state import Address
from ethereum.state_mpt import State
from ethereum_spec_tools.forks import Hardfork

from .spec_api import (
    add_account,
    call_environment,
    create_evm,
    gas_meter,
    set_storage,
    spec_authorization,
    zeroed,
)
from .strategies import CONTRACT_CODE, DELEGATION_PREFIX

SENDER = Address(b"\x01" * 20)
RECIPIENT = Address(b"\x02" * 20)
DELEGATE = Address(b"\x03" * 20)
# Code no other account here holds, so a frame that runs it runs the
# delegate's.
DELEGATE_CODE = bytes(Op.JUMPDEST * 2 + Op.STOP)
COINBASE = Address(b"\x04" * 20)
# An address the transaction's access list names.
LISTED = Address(b"\x05" * 20)
# What the recipient is before the transaction, as the framework names it.
# A creation's target is `EMPTY_ACCOUNT` when fresh and `EOA` when funded.
RECIPIENTS = {
    RecipientType.EMPTY_ACCOUNT: None,
    RecipientType.EOA: b"",
    RecipientType.CONTRACT: CONTRACT_CODE,
    RecipientType.DELEGATION_7702: DELEGATION_PREFIX + DELEGATE,
}

# An authorization to delegate to `DELEGATE`, by a signer that exists.
AUTHORIZES = AuthorizationTuple(
    chain_id=0,
    address=DELEGATE,
    nonce=0,
    secret_key=1,
    creates_account=False,
    first_write=True,
    writes_delegation=True,
)
assert AUTHORIZES.signer is not None
SIGNER = Address(AUTHORIZES.signer)


def environments(
    spec: Hardfork,
    recipient_type: RecipientType,
    *,
    gas_left: int,
    reservoir: int,
    creates: bool = False,
    value: int = 0,
    delegate_warm: bool = False,
    payload: bytes = b"",
    authority: Optional[Tuple[AuthorizationTuple, bool]] = None,
    recipient_code: Optional[bytes] = None,
    recipient_storage: Optional[Dict[int, int]] = None,
    spare_balance: int = 0,
    recipient_balance: int = 1,
    recipient_nonce: int = 0,
    recipient: bytes = RECIPIENT,
    delegate_code: Optional[bytes] = DELEGATE_CODE,
) -> Tuple[Any, Any]:
    """
    Return the block and the transaction a top frame is set up in, with
    `gas_left` to execute on and `reservoir` of state gas.

    The transaction carries the authorization of `authority`, if any, with
    whether its signer exists. The recipient holds `recipient_code` where
    that is given, and what its type holds otherwise, with
    `recipient_balance`. The sender holds the value and `spare_balance`
    more. The transaction goes to `recipient`. The delegate holds
    `delegate_code`, or has no account where that is None.
    """
    vm = spec.module("vm")
    tracker = spec.module("state_tracker")

    block_state = tracker.BlockState(pre_state=State())
    add_account(block_state, SENDER, nonce=1, balance=value + spare_balance)
    code = RECIPIENTS[recipient_type]
    if recipient_code is not None:
        code = recipient_code
    if code is not None:
        # EIP-7523: an account that exists is never empty.
        add_account(
            block_state,
            RECIPIENT,
            nonce=recipient_nonce,
            balance=recipient_balance,
            code=code,
        )
    for key, slot in (recipient_storage or {}).items():
        set_storage(block_state, RECIPIENT, key, slot)
    if delegate_code is not None:
        add_account(
            block_state, DELEGATE, nonce=1, balance=0, code=delegate_code
        )
    authorizations: Tuple[Any, ...] = ()
    if authority is not None:
        authorization, exists = authority
        assert authorization.signer is not None
        if exists:
            add_account(block_state, authorization.signer, nonce=0, balance=1)
        fork_types = spec.module("fork_types")
        authorizations = (spec_authorization(fork_types, authorization),)
    block_env = zeroed(
        vm.BlockEnvironment, state=block_state, coinbase=COINBASE
    )
    tx_env = call_environment(
        vm,
        recipient=recipient,
        is_create=creates,
        value=value,
        data=payload,
        origin=SENDER,
        access_list_addresses={LISTED, DELEGATE}
        if delegate_warm
        else {LISTED},
        authorizations=authorizations,
        state=tracker.TransactionState(parent=block_state),
        execution_gas_grant=Uint(gas_left),
        state_gas_reservoir=Uint(reservoir),
    )
    return block_env, tx_env


def top_frame(
    spec: Hardfork,
    recipient_type: RecipientType,
    *,
    gas_left: int,
    reservoir: int,
    **described: Any,
) -> Tuple[Any, Any]:
    """Set up a transaction's top frame, and return it with its meter."""
    block_env, tx_env = environments(
        spec,
        recipient_type,
        gas_left=gas_left,
        reservoir=reservoir,
        **described,
    )
    meter = gas_meter(spec.module("vm.gas"), gas_left, reservoir)
    return create_evm(spec, block_env, tx_env, meter), meter


def warm_at_the_start(fork: Fork) -> Set[Address]:
    """
    Return the addresses every top frame here starts with warm: the sender
    and the recipient (EIP-2929), the precompiles, the access list
    (EIP-2930) and the fee recipient (EIP-3651).
    """
    precompiles = {Address(precompile) for precompile in fork.precompiles()}
    return {SENDER, RECIPIENT, COINBASE, LISTED} | precompiles


# More gas than any transaction here spends.
AMPLE_GAS = 10_000_000


@dataclass(frozen=True)
class Ran:
    """A transaction that ran: what it reported and the state it left."""

    output: Any
    tracker: Any
    state: Any

    def account(self, address: bytes = RECIPIENT) -> Any:
        """Return the account at `address`."""
        return self.tracker.get_account(self.state, Address(address))

    def held(self, recipient: bytes = RECIPIENT) -> List[int]:
        """Return what the sender and the recipient hold."""
        return [
            int(self.account(address).balance)
            for address in (SENDER, recipient)
        ]

    def slot(self, key: int = 1, address: bytes = RECIPIENT) -> int:
        """Return what a storage slot holds."""
        word = key.to_bytes(32, "big")
        return int(
            self.tracker.get_storage(self.state, Address(address), word)
        )

    def logs(self) -> List[Tuple[Any, ...]]:
        """Return the logs the transaction reported, as plain values."""
        return [
            (
                log.address,
                [bytes(topic) for topic in log.topics],
                bytes(log.data),
            )
            for log in self.output.logs
        ]

    def left(self) -> Tuple[int, int]:
        """Return the gas and the state gas the transaction did not use."""
        return int(self.output.gas_left), int(self.output.state_gas_left)

    def reported(self) -> Tuple[Any, ...]:
        """Return what only code that succeeds may leave."""
        output = self.output
        return output.logs, output.accounts_to_delete, output.refund_counter


def run(
    spec: Hardfork,
    recipient_type: RecipientType = RecipientType.EMPTY_ACCOUNT,
    *,
    gas_left: int = AMPLE_GAS,
    reservoir: int = AMPLE_GAS,
    **described: Any,
) -> Ran:
    """Run the transaction `environments` describes."""
    block_env, tx_env = environments(
        spec,
        recipient_type,
        gas_left=gas_left,
        reservoir=reservoir,
        **described,
    )
    output = spec.module("vm.interpreter").process_top_level(block_env, tx_env)
    return Ran(output, spec.module("state_tracker"), tx_env.state)
