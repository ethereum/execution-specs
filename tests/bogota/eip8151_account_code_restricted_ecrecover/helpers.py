"""
Helpers for the
[EIP-8151: Account Code Restricted ecRecover](https://eips.ethereum.org/EIPS/eip-8151)
tests.
"""

from dataclasses import replace

from execution_testing import (
    EOA,
    Address,
    Alloc,
    Bytecode,
    Bytes,
    CodeGasMeasure,
    Fork,
    Hash,
    Op,
    Opcode,
    Storage,
)
from spec256k1 import PublicKey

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

SECP256K1_GX = (
    0x79BE667EF9DCBBAC55A06295CE870B07029BFCDB2DCE28D959F2815B16F81798
)
"""x-coordinate of the secp256k1 generator."""

# Memory layout of the callers: the 128-byte input, the output word, the
# two words handed to a signer running `VOUCH_CODE`, then the success flag
# of a metered recovery.
INPUT_SIZE = 128
OUTPUT_OFFSET = INPUT_SIZE
VOUCH_ARGS_OFFSET = OUTPUT_OFFSET + 32
VOUCH_ARGS_SIZE = 64
SUCCESS_OFFSET = VOUCH_ARGS_OFFSET + VOUCH_ARGS_SIZE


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


def signed_input_ending_in_zero(signer: EOA) -> EcrecoverInput:
    """
    Return a signature of `signer` whose last byte is zero, so that the
    input can be passed one byte short.
    """
    for counter in range(1, 2**16):
        digest = Hash(counter)
        v, r, s = signer.sign_digest(digest)
        if s % 256 == 0:
            return EcrecoverInput(int.from_bytes(digest), v, r, s)
    raise ValueError("no signature ending in a zero byte found")


def recoverable_for_any_v(v: int) -> EcrecoverInput:
    """
    Return an input over `DIGEST` with `v` that recovers a key under every
    recovery id: `r = 2` stays below the field size when the group order
    is added to it, so only the check on `v` can reject the input.
    """
    return EcrecoverInput(msg_hash=int.from_bytes(DIGEST), v=v, r=2, s=1)


def recovered_ignoring_v(ecrecover_input: EcrecoverInput) -> Address:
    """
    Return the address `ecrecover_input` recovers under recovery id
    `v - 27`, which only a precompile skipping its check on `v` reaches.
    """
    public_key = PublicKey.from_signature_and_message(
        ecrecover_input.r.to_bytes(32, "big")
        + ecrecover_input.s.to_bytes(32, "big")
        + bytes([ecrecover_input.v - 27]),
        ecrecover_input.msg_hash.to_bytes(32, "big"),
    )
    return Address(
        Bytes(public_key.format(compressed=False)[1:]).keccak256()[12:]
    )


REJECTED_INPUTS = (
    "v-29",
    "v-30",
    "v-recovery-id-0",
    "v-recovery-id-1",
    "v-high-bytes",
    "r-above-group-order",
    "s-above-group-order",
)
"""Inputs `rejected_input` builds, each failing one check of ecrecover."""


def rejected_input(
    pre: Alloc, rejection: str, *, code: Bytecode | None = None
) -> tuple[EcrecoverInput, tuple[Address, ...]]:
    """
    Return an input that ecrecover rejects at one check, and every address
    a precompile skipping or loosening that check could recover from it,
    each holding `code` when one is given.
    """
    if rejection in ("v-recovery-id-0", "v-recovery-id-1"):
        # The raw recovery id: read as one, or mapped by its parity as `v`
        # would be, it recovers the signer or the other recovery id's key.
        recovery_id = int(rejection[-1])
        signer = pre.fund_eoa(code=code)
        signed = signed_input(signer)
        if signed.v - 27 != recovery_id:
            # The malleated form recovers the signer under the other id.
            signed = malleated(signed)
        other = recovered_ignoring_v(replace(signed, v=55 - signed.v))
        if code is not None:
            pre.deploy_contract(code, address=other)
        return replace(signed, v=signed.v - 27), (signer, other)
    if rejection == "v-high-bytes":
        # The right `v` with its high bytes set recovers only the signer.
        signer = pre.fund_eoa(code=code)
        signed = signed_input(signer)
        return replace(signed, v=signed.v + 256), (signer,)
    recoverable = recoverable_for_any_v(27)
    if rejection in ("v-29", "v-30"):
        ecrecover_input = replace(recoverable, v=int(rejection[2:]))
    elif rejection == "r-above-group-order":
        # Reduced modulo `N`, or taken as the x-coordinate recovery id 2
        # gives for `r`, `r + N` recovers a key again.
        ecrecover_input = replace(recoverable, r=recoverable.r + SECP256K1N)
    elif rejection == "s-above-group-order":
        # Reduced modulo `N`, `s + N` recovers a key again.
        ecrecover_input = replace(recoverable, s=recoverable.s + SECP256K1N)
    else:
        raise ValueError(f"unknown rejection: {rejection}")
    # A loosened check can pass any of the four recovery ids on, and each
    # recovers a different address from this input.
    recovered = tuple(
        recovered_ignoring_v(replace(recoverable, v=27 + recovery_id))
        for recovery_id in range(4)
    )
    if code is not None:
        for address in recovered:
            pre.deploy_contract(code, address=address)
    return ecrecover_input, recovered


def recover(
    call_opcode: Opcode = Op.STATICCALL,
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


def store_metered_recovery(
    storage: Storage,
    fork: Fork,
    output: int | Address,
    *,
    gas_consumed: int,
    label: str,
    success: bool,
    call_opcode: Op,
    gas: int | Bytecode,
    args_size: int = INPUT_SIZE,
) -> Bytecode:
    """
    Do what `store_recovery` does, and first store the gas the precompile
    consumed, expecting `gas_consumed`: a call forwarding more than the
    price gets the rest back, and one that runs out of gas spends it all.
    """
    call = Op.MSTORE(
        SUCCESS_OFFSET,
        recover(
            call_opcode.with_metadata(address_warm=True),
            gas=gas,
            args_size=args_size,
        ),
    )
    return (
        Op.MSTORE(OUTPUT_OFFSET, SENTINEL)
        # Expanding memory over the flag first keeps expansion out of the
        # measurement.
        + Op.MSTORE(SUCCESS_OFFSET, 0)
        + CodeGasMeasure(
            code=call,
            overhead_cost=call.gas_cost(fork),
            sstore_key=storage.store_next(gas_consumed, f"{label}_gas"),
        )
        + Op.SSTORE(
            storage.store_next(int(success), f"{label}_success"),
            Op.MLOAD(SUCCESS_OFFSET),
        )
        + Op.SSTORE(
            storage.store_next(output, f"{label}_output"),
            Op.MLOAD(OUTPUT_OFFSET),
        )
    )
