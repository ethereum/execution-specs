"""
Helpers for the
[EIP-8565: VOUCH Instruction for ecRecover](https://eips.ethereum.org/EIPS/eip-8565)
tests.
"""

from dataclasses import dataclass
from typing import Any

from execution_testing import (
    Account,
    Address,
    Alloc,
    Bytecode,
    Bytes,
    CodeGasMeasure,
    Fork,
    Frame,
    Op,
    Opcode,
    Storage,
)

from ...frontier.precompiles.spec import EcrecoverInput
from ..eip8141_frame_transactions.spec import Spec as Spec8141
from ..eip8151_account_code_restricted_ecrecover.helpers import (
    INPUT_SIZE,
    OUTPUT_OFFSET,
    SENTINEL,
    SUCCESS_OFFSET,
    recover,
)

VOUCH_CODE = Op.VOUCH(Op.CALLDATALOAD(0), Op.CALLDATALOAD(32)) + Op.STOP
"""
Code of a signer that writes the value in its second call data word to the
vouch storage key in the first, with no authorization of its own.
"""

# Memory layout of the callers continues that of the EIP-8151 callers: the
# 128-byte input, the output word and the success flag of a metered call,
# then the words handed to a signer running `VOUCH_CODE`.
VOUCH_ARGS_OFFSET = SUCCESS_OFFSET + 32
VOUCH_ARGS_SIZE = 64

LOAD_INPUT = Op.CALLDATACOPY(0, 0, INPUT_SIZE)
"""Copy the ecrecover input that the call data starts with into memory."""

APPROVE_ALL = Op.APPROVE(0, 0, Spec8141.APPROVE_EXECUTION_AND_PAYMENT)
"""Code of a sender that approves the transaction unconditionally."""

HALTING_CALL_GAS = 10_000
"""
Gas for a call that is expected to halt. The halt burns all of it, so the
exact amount does not matter: it only has to be small enough to leave the
caller gas for what follows.
"""


def key_of(preimage: bytes) -> int:
    """Return `preimage` hashed into a vouch storage key."""
    return int.from_bytes(Bytes(preimage).keccak256())


def vouch_key(ecrecover_input: EcrecoverInput | bytes) -> int:
    """
    Return the vouch storage key under which the recovered account vouches
    for the 128-byte `ecrecover_input`.
    """
    words = bytes(ecrecover_input)
    assert len(words) == INPUT_SIZE, "a vouch covers the four input words"
    return key_of(words)


def write_vouch(
    account: Address,
    key: int,
    *,
    value: int = 1,
    call_opcode: Opcode = Op.CALL,
    gas: int | Bytecode = Op.GAS,
    call_value: int = 0,
) -> Bytecode:
    """
    Call `account`, which runs `VOUCH_CODE`, with `gas` to write `value` to
    the vouch storage key `key`, leaving whether the call succeeded on the
    stack. The call transfers `call_value` when one is given.
    """
    write_args = Op.MSTORE(VOUCH_ARGS_OFFSET, key) + Op.MSTORE(
        VOUCH_ARGS_OFFSET + 32, value
    )
    if call_value:
        return write_args + call_opcode(
            gas=gas,
            address=account,
            value=call_value,
            args_offset=VOUCH_ARGS_OFFSET,
            args_size=VOUCH_ARGS_SIZE,
        )
    return write_args + call_opcode(
        gas=gas,
        address=account,
        args_offset=VOUCH_ARGS_OFFSET,
        args_size=VOUCH_ARGS_SIZE,
    )


def store_recovery(
    storage: Storage,
    output: int | Address,
    *,
    label: str,
    success: bool = True,
    call_opcode: Opcode = Op.STATICCALL,
    gas: int | Bytecode = Op.GAS,
    args_size: int = INPUT_SIZE,
) -> Bytecode:
    """
    Call ecrecover on the input at the start of memory and store whether the
    call succeeded and the output word, expecting `success` and `output`.
    Expect `SENTINEL` for empty output.
    """
    return (
        Op.MSTORE(OUTPUT_OFFSET, SENTINEL)
        + Op.SSTORE(
            storage.store_next(int(success), f"{label}_success"),
            recover(call_opcode, gas=gas, args_size=args_size),
        )
        + Op.SSTORE(
            storage.store_next(output, f"{label}_output"),
            Op.MLOAD(OUTPUT_OFFSET),
        )
    )


def store_metered_call(
    storage: Storage,
    fork: Fork,
    call: Bytecode,
    *,
    gas_consumed: int,
    success: bool,
    label: str,
) -> Bytecode:
    """
    Run `call`, a call of an account that is already warm, and store the
    gas the called code consumed and whether the call succeeded, expecting
    `gas_consumed` and `success`. A call forwarding more than the code needs
    gets the rest back, and one that halts spends all it was given.
    """
    metered = Op.MSTORE(SUCCESS_OFFSET, call)
    return (
        # Expanding memory over the flag and the call's arguments first
        # keeps expansion out of the measurement.
        Op.MSTORE(VOUCH_ARGS_OFFSET + VOUCH_ARGS_SIZE, 0)
        + CodeGasMeasure(
            code=metered,
            overhead_cost=metered.gas_cost(fork),
            sstore_key=storage.store_next(gas_consumed, f"{label}_gas"),
        )
        + Op.SSTORE(
            storage.store_next(int(success), f"{label}_success"),
            Op.MLOAD(SUCCESS_OFFSET),
        )
    )


@dataclass(frozen=True)
class Target:
    """
    A contract a frame targets: its address, its code, which prices a
    frame whose receipt is checked, and the storage it holds if its frame
    is kept.
    """

    address: Address
    code: Bytecode
    storage: Storage

    @property
    def account(self) -> Account:
        """Return the account expected after a kept frame."""
        return Account(storage=self.storage)

    def frame(self, fork: Fork | None = None, **overrides: Any) -> Frame:
        """
        Return a `DEFAULT` frame targeting the contract. Given a `fork`,
        the frame's receipt expects the state gas of the contract's code,
        and leaves the execution gas open.
        """
        overrides.setdefault("target", self.address)
        if fork is not None:
            overrides.setdefault("code", self.code)
            overrides.setdefault("pin_gas", False)
        return Frame(**overrides)


def deploy_probe(
    pre: Alloc,
    output: int | Address,
    *,
    label: str,
    then: Bytecode | None = None,
) -> Target:
    """
    Deploy a frame target that recovers the input in its frame's data,
    expecting `output`, with `SENTINEL` for empty output, and then runs
    `then`.
    """
    storage = Storage()
    code = LOAD_INPUT + store_recovery(storage, output, label=label)
    if then is not None:
        code += then
    return Target(pre.deploy_contract(code), code, storage)
