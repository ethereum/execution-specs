"""
Standalone System Registry predeployment.

The fork supplies the registry runtime, address and initial application
values before building the first block's access list.
"""

from collections.abc import Mapping

from ethereum_types.bytes import Bytes, Bytes32
from ethereum_types.numeric import U256, Uint

from ethereum.crypto.hash import keccak256
from ethereum.exceptions import InvalidBlock
from ethereum.state import Account, Address, BlockDiff
from ethereum.state_mpt import State, apply_changes_to_state

from .fork import SYSTEM_ADDRESS

AUTHORITY_DOMAIN = (1).to_bytes(32, "big")
VALUE_DOMAIN = bytes(32)


def install_system_registry(
    state: State,
    address: Address,
    runtime: Bytes,
    initial_values: Mapping[Bytes32, U256],
) -> None:
    """
    Install the registry and its initial values in the fork pre-state.

    Seed the constructor's SYSTEM grant. Apply the allocation before
    block execution so it does not enter the first block's access list.
    """
    if not runtime:
        raise InvalidBlock("Empty system registry runtime")
    if state.get_account_optional(address) is not None:
        raise InvalidBlock("System registry address already occupied")

    authority_key = SYSTEM_ADDRESS.rjust(32, b"\0") + AUTHORITY_DOMAIN
    storage = {
        keccak256(key + VALUE_DOMAIN): value
        for key, value in initial_values.items()
    }
    storage[keccak256(authority_key)] = U256(1)
    code_hash = keccak256(runtime)
    apply_changes_to_state(
        state,
        BlockDiff(
            account_changes={
                address: Account(Uint(1), U256(0), code_hash),
            },
            storage_changes={address: storage},
            storage_clears={address},
            code_changes={code_hash: runtime},
        ),
    )
