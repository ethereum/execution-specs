"""
Direct verifier tests for
[EIP-8483: Post-Quantum Material Registration](https://eips.ethereum.org/EIPS/eip-8483).
"""

import json
from pathlib import Path

import pytest
from execution_testing import (
    Account,
    Alloc,
    BuilderPQRegistrationRequest,
    Bytecode,
    Op,
    StateTestFiller,
    Storage,
    Transaction,
    ValidatorPQRegistrationRequest,
)

from .helpers import (
    BUILDER_POP_DOMAIN,
    encode_verifier_calldata,
    verifier_calldata,
    wrong_chain_request,
)
from .spec import Spec, ref_spec_8483

REFERENCE_SPEC_GIT_PATH = ref_spec_8483.git_path
REFERENCE_SPEC_VERSION = ref_spec_8483.version

pytestmark = pytest.mark.valid_from("EIP8483")


def test_leanxmss_verifier_direct_call(
    state_test: StateTestFiller,
    pre: Alloc,
) -> None:
    """
    Call the pre-allocated standalone leanXMSS verifier directly from a state
    test: valid canonical 2,596-byte calls (for both validator and builder
    proofs on chain 1 and chain 2, plus a valid proof with a non-zero 8-byte
    message tail) return 32-byte 1; cryptographic failures (mutated signature,
    little-endian leaf index, swapped P/root public key halves, wrong chain
    ID, wrong PoP domain, target digit-sum below or above 160 with a matching
    Merkle root, and a root comparison bit-0 mismatch with digit-sum 160)
    return 32-byte 0; any non-canonical ABI framing (unpadded 2,588 B,
    trailing zero byte 2,597 B, truncated calldata, non-zero ABI padding at
    both ends of pk/message/sig, non-canonical dynamic offsets or wrong/zero
    lengths at both ends of each word, wrong selector, or non-zero callvalue)
    reverts with empty return data.
    """
    val_request = ValidatorPQRegistrationRequest.from_index(1)
    bld_request = BuilderPQRegistrationRequest.from_index(1)
    valid_padded = verifier_calldata(val_request)
    valid_builder = verifier_calldata(bld_request)
    valid_val_chain2 = verifier_calldata(
        wrong_chain_request(ValidatorPQRegistrationRequest), chain_id=2
    )
    valid_bld_chain2 = verifier_calldata(
        wrong_chain_request(BuilderPQRegistrationRequest), chain_id=2
    )
    assert len(valid_padded) == 2596
    assert len(valid_builder) == 2596

    vectors_path = Path(__file__).parent / "leanxmss_verifier_vectors.json"
    vectors = {
        name: bytes.fromhex(value.removeprefix("0x"))
        for name, value in json.loads(vectors_path.read_text()).items()
        if name != "source"
    }
    vec_pk, vec_msg = vectors["pk"], vectors["message"]
    assert vec_msg[32:] != bytes(8), "vector message must have non-zero tail"
    valid_nonzero_tail, sum_below, sum_above = (
        encode_verifier_calldata(vec_pk, vec_msg, vectors[name])
        for name in (
            "validSignature",
            "sumBelowSignature",
            "sumAboveSignature",
        )
    )

    def flip_byte(data: bytes, offset: int) -> bytes:
        return data[:offset] + bytes([data[offset] ^ 1]) + data[offset + 1 :]

    # Signed for the key whose root has its last bit flipped.
    root_cmp_bit0 = encode_verifier_calldata(
        flip_byte(vec_pk, 39), vec_msg, vectors["rootCmpBit0Signature"]
    )

    # Flip the last byte of the 2,264-byte signature (before the 8 zero
    # ABI padding bytes at the end of the 2,596-byte payload).
    mutated_tail = flip_byte(valid_padded, len(valid_padded) - 9)
    # Reverse the 4-byte big-endian leaf index at ABI signature offset 0x144
    # (leaf 0xa5c37e19 has four distinct bytes, pinning big-endian order).
    sig_offset = 0x144
    le_leaf = (
        valid_padded[:sig_offset]
        + valid_padded[sig_offset : sig_offset + 4][::-1]
        + valid_padded[sig_offset + 4 :]
    )
    assert le_leaf != valid_padded
    # Swap the two 20-byte halves of pk (P || root -> root || P) at ABI
    # offset 0x84, pinning public key byte order.
    pk_offset = 0x84
    swapped_pk = (
        valid_padded[:pk_offset]
        + valid_padded[pk_offset + 20 : pk_offset + 40]
        + valid_padded[pk_offset : pk_offset + 20]
        + valid_padded[pk_offset + 40 :]
    )
    assert swapped_pk != valid_padded
    # Same proof verified against a different chain ID or opposite role domain
    # must return false (32 zero bytes).
    wrong_chain = verifier_calldata(val_request, chain_id=31337)
    wrong_domain = verifier_calldata(val_request, domain=BUILDER_POP_DOMAIN)

    # Strict 2,596-byte canonical ABI revert cases (lean-xmss@v0.2):
    # unpadded 2,588 B, trailing byte 2,597 B, one-byte-short 2,595 B,
    # truncated 2,587 B, non-zero ABI padding in pk/message/sig, non-canonical
    # dynamic offsets for all three arguments, wrong or zero argument lengths,
    # wrong selector, and non-zero callvalue.
    unpadded_2588 = valid_padded[:-8]
    trailing_2597 = valid_padded + b"\x00"
    truncated_2595 = valid_padded[:-1]
    truncated_2587 = valid_padded[:-9]
    nonzero_pk_padding = flip_byte(valid_padded, 0xAC)
    nonzero_msg_padding = flip_byte(valid_padded, 0x10C)
    nonzero_sig_padding = flip_byte(valid_padded, 2595)
    non_canonical_offset_pk = flip_byte(valid_padded, 0x23)
    non_canonical_offset_msg = flip_byte(valid_padded, 0x43)
    non_canonical_offset_sig = flip_byte(valid_padded, 0x63)
    wrong_pk_length = flip_byte(valid_padded, 0x83)
    zero_pk_length = valid_padded[:0x64] + bytes(32) + valid_padded[0x84:]
    wrong_msg_length = flip_byte(valid_padded, 0xE3)
    zero_msg_length = valid_padded[:0xC4] + bytes(32) + valid_padded[0xE4:]
    wrong_sig_length = flip_byte(valid_padded, 0x143)
    zero_sig_length = valid_padded[:0x124] + bytes(32) + valid_padded[0x144:]
    wrong_selector = flip_byte(valid_padded, 0)

    storage = Storage()
    # Keep the 32-byte return buffer at memory 0 and copy each ABI payload to
    # offset 32, pre-filling memory 0 with a sentinel before each call so the
    # verifier must overwrite it on return (and leave it untouched on revert).
    payload_offset = 32
    cases: tuple[tuple[bytes, int, int, int, int, int], ...] = (
        # (payload, call_value, prefill, expected_success, rds, expected_word)
        (valid_padded, 0, 0, 1, 32, 1),
        (valid_builder, 0, 0, 1, 32, 1),
        (valid_val_chain2, 0, 0, 1, 32, 1),
        (valid_bld_chain2, 0, 0, 1, 32, 1),
        (valid_nonzero_tail, 0, 0, 1, 32, 1),
        (mutated_tail, 0, 0xFF, 1, 32, 0),
        (le_leaf, 0, 0xFF, 1, 32, 0),
        (swapped_pk, 0, 0xFF, 1, 32, 0),
        (wrong_chain, 0, 0xFF, 1, 32, 0),
        (wrong_domain, 0, 0xFF, 1, 32, 0),
        (sum_below, 0, 0xFF, 1, 32, 0),
        (sum_above, 0, 0xFF, 1, 32, 0),
        (root_cmp_bit0, 0, 0xFF, 1, 32, 0),
        (unpadded_2588, 0, 0xFF, 0, 0, 0xFF),
        (trailing_2597, 0, 0xFF, 0, 0, 0xFF),
        (truncated_2595, 0, 0xFF, 0, 0, 0xFF),
        (truncated_2587, 0, 0xFF, 0, 0, 0xFF),
        (nonzero_pk_padding, 0, 0xFF, 0, 0, 0xFF),
        (nonzero_msg_padding, 0, 0xFF, 0, 0, 0xFF),
        (nonzero_sig_padding, 0, 0xFF, 0, 0, 0xFF),
        (non_canonical_offset_pk, 0, 0xFF, 0, 0, 0xFF),
        (non_canonical_offset_msg, 0, 0xFF, 0, 0, 0xFF),
        (non_canonical_offset_sig, 0, 0xFF, 0, 0, 0xFF),
        (wrong_pk_length, 0, 0xFF, 0, 0, 0xFF),
        (zero_pk_length, 0, 0xFF, 0, 0, 0xFF),
        (wrong_msg_length, 0, 0xFF, 0, 0, 0xFF),
        (zero_msg_length, 0, 0xFF, 0, 0, 0xFF),
        (wrong_sig_length, 0, 0xFF, 0, 0, 0xFF),
        (zero_sig_length, 0, 0xFF, 0, 0, 0xFF),
        (wrong_selector, 0, 0xFF, 0, 0, 0xFF),
        (valid_padded, 1, 0xFF, 0, 0, 0xFF),
        # Equal to the right size in its low byte.
        (valid_padded + bytes(256), 0, 0xFF, 0, 0, 0xFF),
        # Last selector byte, first byte of each ABI word, far end of each
        # padding run.
        *(
            (flip_byte(valid_padded, i), 0, 0xFF, 0, 0, 0xFF)
            for i in (3, 4, 0x24, 0x44, 0x64, 0xC4, 0x124, 0xC3, 0x123, 2588)
        ),
        # Each offset with its last byte zero, below the canonical value.
        *(
            (
                valid_padded[:i] + bytes(1) + valid_padded[i + 1 :],
                0,
                0xFF,
                0,
                0,
                0xFF,
            )
            for i in (0x23, 0x43, 0x63)
        ),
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
