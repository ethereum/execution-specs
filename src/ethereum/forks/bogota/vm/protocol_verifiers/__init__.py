"""
Protocol verifiers of [EIP-8141], one per signature scheme the protocol
supports.

A protocol verifier is a reserved, _claim-only_ address: it is valid only
as the verifier of a [`PROOF`][p] frame. Any other message call to it,
from EVM code or as the target of another frame, halts exceptionally.

A proof frame evaluates its protocol verifier natively, without executing
EVM code and without reading state. The verifier takes the frame's
resolved claim, `k || m || key || msg`, followed by its proof. If the
frame's remaining execution gas does not cover the verifier's cost, the
claim fails without verification. Otherwise the claim holds if and only
if the verifier accepts its input: the secp256k1 verifier requires a
32-byte `msg` and the leanSPHINCS verifier a 40-byte one, and `proof`
must be a valid signature of `msg` under `key`.

[EIP-8141]: https://eips.ethereum.org/EIPS/eip-8141
[p]: ref:ethereum.forks.bogota.transactions.frame_transaction.FrameMode.PROOF
"""  # noqa: E501

from ethereum_types.bytes import Bytes

from ethereum.utils.byte import left_pad_zero_bytes

from ...utils.hexadecimal import hex_to_address

# The EIP assigns these addresses provisionally, for devnets. Final
# addresses must lie within the range EIP-1352 reserves for precompiles,
# outside the active precompiles and the range EIP-7587 reserves for
# RIPs.
SECP256K1_VERIFIER_ADDRESS = hex_to_address("0x81a1")
LEANSPHINCS_VERIFIER_ADDRESS = hex_to_address("0x81a3")


def address_key(address: Bytes) -> Bytes:
    """
    Return the 32-byte `key` naming the 20-byte `address`, left-padded.
    """
    return left_pad_zero_bytes(address, 32)
