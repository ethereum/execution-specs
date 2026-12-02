"""
The `LEANSPHINCS_VERIFIER` precompile of [EIP-8141], which verifies a
leanSPHINCS signature of `msg` under the public key `key`.

[EIP-8141]: https://eips.ethereum.org/EIPS/eip-8141
"""

from ethereum.crypto import lean_sphincs

from ....vm import Evm
from ....vm.gas import GasCosts, charge_gas
from ...exceptions import InvalidProof
from . import succeed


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
    if len(data) != 64 + lean_sphincs.SIGNATURE_LENGTH:
        raise InvalidProof("malformed leanSPHINCS verifier input")
    if not lean_sphincs.verify(data[0:32], data[32:64], data[64:]):
        raise InvalidProof("invalid leanSPHINCS signature")

    succeed(evm)
