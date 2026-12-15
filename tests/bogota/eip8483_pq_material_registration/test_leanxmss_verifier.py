"""
Direct verifier tests for
[EIP-8483: Post-Quantum Material Registration](https://eips.ethereum.org/EIPS/eip-8483).
"""

import pytest
from execution_testing import (
    Account,
    Alloc,
    Op,
    StateTestFiller,
    Storage,
    Transaction,
    ValidatorPQRegistrationRequest,
)

from .helpers import verifier_calldata
from .spec import Spec, ref_spec_8483

REFERENCE_SPEC_GIT_PATH = ref_spec_8483.git_path
REFERENCE_SPEC_VERSION = ref_spec_8483.version

pytestmark = pytest.mark.valid_from("Bogota")


def test_leanxmss_verifier_direct_call(
    state_test: StateTestFiller,
    pre: Alloc,
) -> None:
    """
    Call the pre-allocated standalone leanXMSS verifier directly from a state
    test: a valid proof returns 32-byte 1, and a 1-bit flip in the signature
    returns 32-byte 0.
    """
    valid_payload = verifier_calldata(
        ValidatorPQRegistrationRequest.from_index(1)
    )
    # Flip the last byte of the 2,260-byte signature (before the 12 zero
    # ABI padding bytes at the end of the 2,500-byte payload).
    sig_end = len(valid_payload) - 13
    invalid_payload = (
        valid_payload[:sig_end]
        + bytes([valid_payload[sig_end] ^ 1])
        + valid_payload[sig_end + 1 :]
    )

    storage = Storage()
    # Keep the 32-byte return buffer at memory 0 and copy each ABI payload to
    # offset 32, pre-filling memory 0 with the opposite value before each call
    # so the verifier must overwrite it.
    payload_offset = 32
    code = (
        Op.CALLDATACOPY(payload_offset, 0, len(valid_payload))
        + Op.MSTORE(0, 0)
        + Op.SSTORE(
            storage.store_next(1),
            Op.STATICCALL(
                Op.GAS,
                Spec.LEANXMSS_VERIFIER,
                payload_offset,
                len(valid_payload),
                0,
                32,
            ),
        )
        + Op.SSTORE(storage.store_next(32), Op.RETURNDATASIZE)
        + Op.SSTORE(storage.store_next(1), Op.MLOAD(0))
        + Op.CALLDATACOPY(
            payload_offset, len(valid_payload), len(invalid_payload)
        )
        + Op.MSTORE(0, 0xFF)
        + Op.SSTORE(
            storage.store_next(1),
            Op.STATICCALL(
                Op.GAS,
                Spec.LEANXMSS_VERIFIER,
                payload_offset,
                len(invalid_payload),
                0,
                32,
            ),
        )
        + Op.SSTORE(storage.store_next(32), Op.RETURNDATASIZE)
        + Op.SSTORE(storage.store_next(0), Op.MLOAD(0))
    )
    caller = pre.deploy_contract(code, storage=storage.canary())

    state_test(
        pre=pre,
        tx=Transaction(
            sender=pre.fund_eoa(),
            to=caller,
            data=valid_payload + invalid_payload,
        ),
        post={caller: Account(storage=storage)},
    )
