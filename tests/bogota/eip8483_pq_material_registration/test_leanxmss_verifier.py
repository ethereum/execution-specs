"""
Direct verifier tests for
[EIP-8483: Post-Quantum Material Registration](https://eips.ethereum.org/EIPS/eip-8483).
"""

import pytest
from execution_testing import (
    Account,
    Alloc,
    Bytecode,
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
    test: the canonical ABI encoding of a valid proof returns 32-byte 1;
    cryptographic failures (mutated signature, little-endian leaf index,
    swapped P/root public key halves, wrong chain ID) return 32-byte 0; any
    other encoding of the same arguments, a wrong selector or a non-zero
    callvalue reverts with empty return data.
    """
    request = ValidatorPQRegistrationRequest.from_index(1)
    valid = verifier_calldata(request)

    def flip(index: int) -> bytes:
        return valid[:index] + bytes([valid[index] ^ 1]) + valid[index + 1 :]

    # Flip the last byte of the 2,264-byte signature (before the 8 zero
    # ABI padding bytes at the end of the 2,596-byte payload).
    mutated_tail = flip(len(valid) - 9)
    # Reverse the 4-byte big-endian leaf index at ABI signature offset 0x144
    # (leaf 0xa5c37e19 has four distinct bytes, pinning big-endian order).
    sig_offset = 0x144
    le_leaf = (
        valid[:sig_offset]
        + valid[sig_offset : sig_offset + 4][::-1]
        + valid[sig_offset + 4 :]
    )
    assert le_leaf != valid
    # Swap the two 20-byte halves of pk (P || root -> root || P) at ABI
    # offset 0x84, pinning public key byte order.
    pk_offset = 0x84
    swapped_pk = (
        valid[:pk_offset]
        + valid[pk_offset + 20 : pk_offset + 40]
        + valid[pk_offset : pk_offset + 20]
        + valid[pk_offset + 40 :]
    )
    assert swapped_pk != valid
    # Same proof verified against a different chain ID must return false.
    wrong_chain = verifier_calldata(request, chain_id=31337)
    # Everything but the canonical encoding reverts with empty return data.
    non_canonical = (
        # The selector.
        flip(0),
        # The last byte of each offset and of each length.
        *(flip(4 + 32 * word + 31) for word in range(3)),
        *(flip(length + 31) for length in (0x64, 0xC4, 0x124)),
        # The first and last padding byte of each argument.
        *(flip(index) for index in (0xAC, 0xC3, 0x10C, 0x123, 0xA1C, 0xA23)),
        # The signature's padding left out in whole or in part, and one byte
        # after it.
        valid[:-8],
        valid[:-1],
        valid + bytes(1),
    )

    storage = Storage()
    # Keep the 32-byte return buffer at memory 0 and copy each ABI payload to
    # offset 32, pre-filling memory 0 with a sentinel before each call so the
    # verifier must overwrite it on return (and leave it untouched on revert).
    payload_offset = 32
    cases: tuple[tuple[bytes, int, int, int, int, int], ...] = (
        # (payload, call_value, prefill, expected_success, rds, expected_word)
        (valid, 0, 0, 1, 32, 1),
        (mutated_tail, 0, 0xFF, 1, 32, 0),
        (le_leaf, 0, 0xFF, 1, 32, 0),
        (swapped_pk, 0, 0xFF, 1, 32, 0),
        (wrong_chain, 0, 0xFF, 1, 32, 0),
        *((payload, 0, 0xFF, 0, 0, 0xFF) for payload in non_canonical),
        (valid, 1, 0xFF, 0, 0, 0xFF),
    )
    code = Bytecode()
    calldata_offset = 0
    for payload, value, prefill, success, rds, word in cases:
        call_op = (
            Op.CALL(
                Op.GAS,
                Spec.LEANXMSS_VERIFIER,
                value,
                payload_offset,
                len(payload),
                0,
                32,
            )
            if value
            else Op.STATICCALL(
                Op.GAS,
                Spec.LEANXMSS_VERIFIER,
                payload_offset,
                len(payload),
                0,
                32,
            )
        )
        code += (
            Op.CALLDATACOPY(payload_offset, calldata_offset, len(payload))
            + Op.MSTORE(0, prefill)
            + Op.SSTORE(storage.store_next(success), call_op)
            + Op.SSTORE(storage.store_next(rds), Op.RETURNDATASIZE)
            + Op.SSTORE(storage.store_next(word), Op.MLOAD(0))
        )
        calldata_offset += len(payload)
    caller = pre.deploy_contract(code, balance=1, storage=storage.canary())

    state_test(
        pre=pre,
        tx=Transaction(
            sender=pre.fund_eoa(),
            to=caller,
            data=b"".join(payload for payload, *_ in cases),
        ),
        post={caller: Account(storage=storage, balance=1)},
    )
