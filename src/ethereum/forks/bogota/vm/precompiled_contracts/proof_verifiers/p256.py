"""
The `P256_VERIFIER` precompile of [EIP-8141], which verifies a P-256
signature of `msg` by the public key whose address is `key`.

[EIP-8141]: https://eips.ethereum.org/EIPS/eip-8141
"""

from typing import Final

from ethereum_types.numeric import U256

from ethereum.crypto.elliptic_curve import (
    SECP256R1N,
    SECP256R1P,
    is_on_curve_secp256r1,
    secp256r1_verify,
)
from ethereum.crypto.hash import Hash32, keccak256
from ethereum.exceptions import InvalidSignatureError

from ....vm import Evm
from ....vm.gas import GasCosts, charge_gas
from ...exceptions import InvalidProof
from . import address_key, succeed

P256_PROOF_LENGTH: Final[int] = 128
"""
Length of a `P256_VERIFIER` proof: `r || s || qx || qy`.
"""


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
