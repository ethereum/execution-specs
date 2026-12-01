"""
Ethereum Virtual Machine (EVM) PROOF VERIFIER PRECOMPILED CONTRACTS.

.. contents:: Table of Contents
    :backlinks: none
    :local:

Introduction
------------

Implementation of the verifier precompiles introduced by [EIP-8141], one per
signature scheme the protocol supports. Each takes the input
`key (32 bytes) || msg (32 bytes) || proof` and, if `proof` is a valid
signature of `msg` under `key`, returns the 32-byte word 1.

Each charges its fixed cost on every input. A call that fails — because its
input is malformed or its signature invalid — halts exceptionally, consuming
all gas given to it.

[EIP-8141]: https://eips.ethereum.org/EIPS/eip-8141
"""

from typing import Final

from ethereum_types.bytes import Bytes
from ethereum_types.numeric import U256

from ethereum.crypto import lean_sphincs
from ethereum.crypto.elliptic_curve import (
    SECP256K1N,
    SECP256R1N,
    SECP256R1P,
    is_on_curve_secp256r1,
    secp256k1_recover,
    secp256r1_verify,
)
from ethereum.crypto.hash import Hash32, keccak256
from ethereum.exceptions import InvalidSignatureError
from ethereum.utils.byte import left_pad_zero_bytes

from ...vm import Evm
from ...vm.exceptions import InvalidProof
from ...vm.gas import GasCosts, charge_gas

SECP256K1_PROOF_LENGTH: Final[int] = 65
"""
Length of a `SECP256K1_VERIFIER` proof: `v || r || s`.
"""

P256_PROOF_LENGTH: Final[int] = 128
"""
Length of a `P256_VERIFIER` proof: `r || s || qx || qy`.
"""


def succeed(evm: Evm) -> None:
    """
    Return the word 1, which tells a verifier precompile's success apart
    from a call to an address without code.
    """
    evm.output = left_pad_zero_bytes(b"\x01", 32)


def address_key(address: Bytes) -> Bytes:
    """
    Return the 32-byte `key` naming the 20-byte `address`, left-padded.
    """
    return left_pad_zero_bytes(address, 32)


def secp256k1_verifier(evm: Evm) -> None:
    """
    Verify a secp256k1 signature of `msg` by the address `key`.

    The proof is `v || r || s`: `v` is the recovery id, 0 or 1, and `r`
    and `s` must be canonical, with low `s` per [EIP-2], so each
    signature has one encoding.

    [EIP-2]: https://eips.ethereum.org/EIPS/eip-2
    """
    data = evm.call_data

    # GAS
    charge_gas(evm, GasCosts.PRECOMPILE_SECP256K1_VERIFIER)

    # OPERATION
    if len(data) != 64 + SECP256K1_PROOF_LENGTH:
        raise InvalidProof("malformed secp256k1 verifier input")
    key = data[0:32]
    msg = Hash32(data[32:64])
    v = U256(data[64])
    r = U256.from_be_bytes(data[65:97])
    s = U256.from_be_bytes(data[97:129])

    if v > U256(1):
        raise InvalidProof("bad v")
    if r == U256(0) or r >= SECP256K1N:
        raise InvalidProof("bad r")
    if s == U256(0) or s > SECP256K1N // U256(2):
        raise InvalidProof("bad s")

    try:
        public_key = secp256k1_recover(r, s, v, msg)
    except InvalidSignatureError as e:
        raise InvalidProof("signature recovery failed") from e

    if key != address_key(keccak256(public_key)[12:32]):
        raise InvalidProof("signer does not match key")

    succeed(evm)


def p256_verifier(evm: Evm) -> None:
    """
    Verify a P-256 signature of `msg` by the public key whose address is
    `key`.

    The proof is `r || s || qx || qy`, and the address of the public key
    is `keccak256(qx || qy)[12:]`. `r` and `s` must be canonical, with low
    `s`, so each signature has one encoding; the signature must otherwise
    pass `P256VERIFY`.
    """
    data = evm.call_data

    # GAS
    charge_gas(evm, GasCosts.PRECOMPILE_P256_VERIFIER)

    # OPERATION
    if len(data) != 64 + P256_PROOF_LENGTH:
        raise InvalidProof("malformed p256 verifier input")
    key = data[0:32]
    msg = Hash32(data[32:64])
    r = U256.from_be_bytes(data[64:96])
    s = U256.from_be_bytes(data[96:128])
    qx = U256.from_be_bytes(data[128:160])
    qy = U256.from_be_bytes(data[160:192])

    # P256VERIFY accepts a high `s`, so the low-`s` rule that gives each
    # signature one encoding is checked here.
    if r == U256(0) or r >= SECP256R1N:
        raise InvalidProof("bad r")
    if s == U256(0) or s > SECP256R1N // U256(2):
        raise InvalidProof("bad s")
    if key != address_key(keccak256(data[128:192])[12:32]):
        raise InvalidProof("public key does not match key")

    # The checks of P256VERIFY on the public key.
    if qx >= SECP256R1P or qy >= SECP256R1P:
        raise InvalidProof("public key coordinate out of range")
    if qx == U256(0) and qy == U256(0):
        raise InvalidProof("public key at infinity")
    if not is_on_curve_secp256r1(qx, qy):
        raise InvalidProof("public key not on curve")
    try:
        secp256r1_verify(r, s, qx, qy, msg)
    except InvalidSignatureError as e:
        raise InvalidProof("invalid p256 signature") from e

    succeed(evm)


def leansphincs_verifier(evm: Evm) -> None:
    """
    Verify a leanSPHINCS signature of `msg` under the public key `key`.

    The key is the public key's 16-byte `PK.seed` followed by its 16-byte
    `PK.root`, and the proof is the signature. Every string of the
    signature's length encodes exactly one signature, and the scheme is
    strongly unforgeable, so a valid signature cannot be altered without
    the secret key.
    """
    data = evm.call_data

    # GAS
    charge_gas(evm, GasCosts.PRECOMPILE_LEANSPHINCS_VERIFIER)

    # OPERATION
    if len(data) != (
        lean_sphincs.PUB_KEY_SIZE
        + lean_sphincs.MESSAGE_LEN
        + lean_sphincs.SIG_SIZE
    ):
        raise InvalidProof("malformed leanSPHINCS verifier input")
    public_key = lean_sphincs.decode_public_key(data[0:32])
    signature = lean_sphincs.decode_signature(data[64:])
    if not lean_sphincs.verify(public_key, data[32:64], signature):
        raise InvalidProof("invalid leanSPHINCS signature")

    succeed(evm)
