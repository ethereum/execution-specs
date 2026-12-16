"""
Ethereum Virtual Machine (EVM) VOUCH PRECOMPILED CONTRACT.

.. contents:: Table of Contents
    :backlinks: none
    :local:

Introduction
------------

Implementation of the `VOUCH` precompiled contract.
"""

from ethereum_types.bytes import Bytes
from ethereum_types.numeric import U256

from ethereum.crypto.hash import Hash32, keccak256

from ...state_tracker import vouch_for_signature
from ...vm import Evm
from ...vm.exceptions import WriteInStaticContext
from ...vm.gas import GasCosts, charge_gas
from ...vm.memory import buffer_read
from . import VOUCH_ADDRESS


def signature_key(data: Bytes) -> Hash32:
    """
    Name the signature that `ECRECOVER` would read from `data`.

    The key covers the four input words as recovery reads them, so call
    data that is shorter or longer than those words names its zero-padded
    or truncated form.
    """
    return keccak256(buffer_read(data, U256(0), U256(128)))


def vouch(evm: Evm) -> None:
    """
    Vouch, on behalf of the calling account, for the signature in the
    input for the rest of the transaction.

    While the vouch lasts, [`ecrecover`] returns the address the signature
    recovers to when that address is the vouching account, even if the
    account holds code that would otherwise withhold it. The signature is
    not checked here: a vouch for a signature that does not recover to the
    vouching account is never looked up.

    Only a call that runs the precompile in its own context vouches. A
    `DELEGATECALL` or `CALLCODE` to it runs in the context of the code
    that made the call, whose caller may be another account, so such a
    call vouches for nothing.

    A vouch belongs to the transaction state: it is undone with the call
    that made it, and it outlives the frame it was made in.

    [`ecrecover`]: ref:ethereum.forks.bogota.vm.precompiled_contracts.ecrecover.ecrecover
    """  # noqa: E501
    if evm.is_static:
        raise WriteInStaticContext

    # GAS
    charge_gas(evm, GasCosts.PRECOMPILE_VOUCH)

    # OPERATION
    if evm.current_target != VOUCH_ADDRESS:
        return

    vouch_for_signature(
        evm.tx_env.state, evm.caller, signature_key(evm.call_data)
    )
