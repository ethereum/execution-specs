"""
The `SECP256K1_VERIFIER` precompile of [EIP-8141], which verifies a
secp256k1 signature of `msg` by the address `key`.

[EIP-8141]: https://eips.ethereum.org/EIPS/eip-8141
"""

from typing import Final

from ethereum_types.numeric import U256

from ethereum.crypto.elliptic_curve import SECP256K1N, secp256k1_recover
from ethereum.crypto.hash import Hash32, keccak256
from ethereum.exceptions import InvalidSignatureError

from ....vm import Evm
from ....vm.gas import GasCosts, charge_gas
from ...exceptions import InvalidProof
from . import address_key, succeed

SECP256K1_PROOF_LENGTH: Final[int] = 65
"""
Length of a `SECP256K1_VERIFIER` proof: `v || r || s`.
"""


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
