"""
Helpers for the
[EIP-8151: Account Code Restricted ecRecover](https://eips.ethereum.org/EIPS/eip-8151)
tests.
"""

from execution_testing import (
    EOA,
    Address,
    Alloc,
    Bytecode,
    Bytes,
    Op,
    Storage,
)

from ...frontier.precompiles.spec import EcrecoverInput
from .spec import Spec

DIGEST = Bytes(b"account code restricted ecrecover").keccak256()
"""Message hash that every signer signs."""

LEGACY_FIXED_GAS = 3000
"""
Flat fee that ecrecover charged before it read the recovered account, which
deployed contracts forward as a fixed amount. Written out, not read from
the fork, as those contracts cannot follow a repricing.
"""

SENTINEL = 2**256 - 1
"""Word written over the output, so that empty output leaves it in place."""

CONTRACT_CODE = Op.SSTORE(0, 1) + Op.STOP
"""Code other than a delegation designation, so its signer is withheld."""

VOUCH_CODE = Op.TSTORE(Op.CALLDATALOAD(0), Op.CALLDATALOAD(32)) + Op.STOP
"""
Code of a signer that writes the value in its second call data word to the
transient storage key in the first, with no authorization of its own.
"""

SECP256K1N = 0xFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFEBAAEDCE6AF48A03BBFD25E8CD0364141
"""Order of the secp256k1 group."""

# Memory layout of the callers: the 128-byte input, the output word, then
# the two words handed to a signer running `VOUCH_CODE`.
INPUT_SIZE = 128
OUTPUT_OFFSET = INPUT_SIZE
VOUCH_ARGS_OFFSET = OUTPUT_OFFSET + 32
VOUCH_ARGS_SIZE = 64


def fund_signer(pre: Alloc, *, has_code: bool) -> EOA:
    """
    Fund a signer, giving it code other than a delegation designation when
    `has_code` is set.
    """
    if has_code:
        return pre.fund_eoa(code=CONTRACT_CODE)
    return pre.fund_eoa()


def signed_input(signer: EOA, *, v: int | None = None) -> EcrecoverInput:
    """
    Return the ecrecover input carrying the signer's signature over
    `DIGEST`, with `v` replaced when one is given.
    """
    signed_v, r, s = signer.sign_digest(DIGEST)
    return EcrecoverInput(
        msg_hash=int.from_bytes(DIGEST),
        v=signed_v if v is None else v,
        r=r,
        s=s,
    )


def recover(
    call_opcode: Op = Op.STATICCALL,
    *,
    gas: int | Bytecode = Op.GAS,
    args_offset: int = 0,
    args_size: int = INPUT_SIZE,
    ret_size: int = 32,
) -> Bytecode:
    """
    Call ecrecover on the `args_size` bytes of input at `args_offset`,
    writing up to `ret_size` bytes of output at `OUTPUT_OFFSET`.
    """
    return call_opcode(
        gas=gas,
        address=Spec.ECRECOVER,
        args_offset=args_offset,
        args_size=args_size,
        ret_offset=OUTPUT_OFFSET,
        ret_size=ret_size,
    )


def malleated(ecrecover_input: EcrecoverInput) -> EcrecoverInput:
    """
    Return the other signature that the same key holds over the same hash:
    `s` negated and the recovery id flipped.
    """
    return EcrecoverInput(
        msg_hash=ecrecover_input.msg_hash,
        v=27 + 28 - ecrecover_input.v,
        r=ecrecover_input.r,
        s=SECP256K1N - ecrecover_input.s,
    )


def vouch_slot(ecrecover_input: EcrecoverInput | bytes) -> int:
    """
    Return the transient storage key under which the recovered account
    vouches for the 128-byte `ecrecover_input`.
    """
    words = bytes(ecrecover_input)
    assert len(words) == INPUT_SIZE, "a vouch covers the four input words"
    return int.from_bytes(Bytes(Spec.VOUCH_PREFIX + words).keccak256())


def write_vouch(
    account: Address,
    slot: int,
    *,
    value: int = 1,
    call_opcode: Op = Op.CALL,
    gas: int | Bytecode = Op.GAS,
) -> Bytecode:
    """
    Call `account`, which runs `VOUCH_CODE`, with `gas` to write `value` to
    the transient storage key `slot`, leaving whether the call succeeded on
    the stack.
    """
    return (
        Op.MSTORE(VOUCH_ARGS_OFFSET, slot)
        + Op.MSTORE(VOUCH_ARGS_OFFSET + 32, value)
        + call_opcode(
            gas=gas,
            address=account,
            args_offset=VOUCH_ARGS_OFFSET,
            args_size=VOUCH_ARGS_SIZE,
        )
    )


def store_recovery(
    storage: Storage,
    output: int | Address,
    *,
    label: str,
    success: bool = True,
    call_opcode: Op = Op.STATICCALL,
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
