"""
Mapping of the protocol verifiers of [EIP-8141] to their gas costs and
implementations.

[EIP-8141]: https://eips.ethereum.org/EIPS/eip-8141
"""

from dataclasses import dataclass
from typing import Callable, Dict, final

from ethereum_types.bytes import Bytes
from ethereum_types.frozen import slotted_freezable

from ethereum.state import Address

from ...fork_types import ExecutionGas
from ..gas import GasCosts
from . import (
    LEANSPHINCS_VERIFIER_ADDRESS,
    P256_VERIFIER_ADDRESS,
    SECP256K1_VERIFIER_ADDRESS,
)
from .leansphincs import leansphincs_verifier
from .p256 import p256_verifier
from .secp256k1 import secp256k1_verifier


@final
@slotted_freezable
@dataclass
class ProtocolVerifier:
    """
    What defines a protocol verifier besides its address: its gas cost and
    its verification.
    """

    gas_cost: ExecutionGas
    """
    Execution gas that a [`PROOF`][p] frame's budget must cover, after the
    frame's entry access charge, for its claim to hold.

    [p]: ref:ethereum.forks.bogota.transactions.frame_transaction.FrameMode.PROOF
    """  # noqa: E501

    verify: Callable[[Bytes], bool]
    """
    Check whether the proof in the input `key || msg || proof` is a valid
    signature of `msg` under `key`.
    """


PROTOCOL_VERIFIERS: Dict[Address, ProtocolVerifier] = {
    SECP256K1_VERIFIER_ADDRESS: ProtocolVerifier(
        gas_cost=GasCosts.PROTOCOL_VERIFIER_SECP256K1,
        verify=secp256k1_verifier,
    ),
    P256_VERIFIER_ADDRESS: ProtocolVerifier(
        gas_cost=GasCosts.PROTOCOL_VERIFIER_P256,
        verify=p256_verifier,
    ),
    LEANSPHINCS_VERIFIER_ADDRESS: ProtocolVerifier(
        gas_cost=GasCosts.PROTOCOL_VERIFIER_LEANSPHINCS,
        verify=leansphincs_verifier,
    ),
}
