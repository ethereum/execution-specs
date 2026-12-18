"""
Test RETURNDATASIZE and the output area after a precompile call.

Ported from:
state_tests/stReturnDataTest/call_ecrec_success_empty_then_returndatasizeFiller.json
state_tests/stReturnDataTest/modexp_modsize0_returndatasizeFiller.json

@manually-enhanced: Do not overwrite. Two fillers parametrized by call
opcode and by precompile input, with the call result, output word and
RETURNDATASIZE derived from it. A call first fills the buffer, so an
emptied buffer shows, and the output area is pre-set, so a missing write
shows.
"""

import pytest
from _pytest.mark.structures import ParameterSet
from execution_testing import (
    Account,
    Alloc,
    Bytecode,
    Hash,
    Op,
    Opcode,
    StateTestFiller,
    Transaction,
)

REFERENCE_SPEC_GIT_PATH = "N/A"
REFERENCE_SPEC_VERSION = "N/A"

ECRECOVER_PRECOMPILE = 0x01
MODEXP_PRECOMPILE = 0x05
OUTPUT_OFFSET = 0x400
OUTPUT_AREA_WORD = 0x112233445566778899AABBCCDDEEFF
PRESET_VALUE = 0xFFFFFFFF

TRUNCATED_100 = bytes.fromhex(
    "5442ddc2b70f66c1f6d2b296c0a875be7eddd0a80958cbc7425f1899ccf90511"
    "a5c318226e48ee23f130b44dc17a691ce66be5da18b85ed7943535b205aa125e"
    "9f59294a00f05155c23e97dac6b3a00b0c63c8411bf815fc183b420b4d9dc5f7"
    "15040d5c60957f52d334b843197adec58c131c907cd96059fc5adce9dda351b5"
    "df3d666fcf3eb63c46851c1816e323f2119ebdf5ef35"
)
TRUNCATED_256 = bytes.fromhex(
    "f536269e59acdb356459b59f1ea6acc924650f8f05dae101a3b463d33342dcc6"
    "265d1ba9465fd0f1106b3f03a4af0a0b553e8b6ba8682584ba19c3835430ff31"
    "0904a717282064031bcf9185dd172dad65305ee0e61d0c638b0a0ef0f4e51653"
    "996020c2723faea116881e25fb3d554dbc51b180052c981fc79ca93567eb6ff0"
    "e619deeb2984ae3ca232523aa5bd21ea4f8caa12cb8cd90dbafb9bd6951dcaef"
    "0fc4a74d195f5341bc6c3d7217df82597b84c4e1bbef4f2ce8c32aedbd99430f"
    "4e1a59b886c4ceb9bf7a00a415c207f3a4ccf95d5483642f95a9b240806c508c"
    "29bb48de38c8e1229257d5d807229fb3708ad6ac619b133fd7c1fe3c375f90ce"
    "55689018465a8a3d7c08097d415c702e7f57fcd6de6ea55cca75c49b835c6c90"
    "172753948fbd5dee5a74a422e3169d0cf5665ffc9198dc7f3fa502da817f1c81"
    "af0843ef5bec2ca2e8f3e24a76ac7322dab5a5bda802b247f1cf5282936cd1cb"
    "115f40e71db8d62b58c7d6c0ae7c78888987c22ff6afae345ade859a9beb127d"
)


def modexp_input(
    base_size: int, exponent_size: int, modulus_size: int, values: bytes
) -> bytes:
    """Return a MODEXP input: the three lengths, then the values."""
    return bytes(
        Hash(base_size) + Hash(exponent_size) + Hash(modulus_size) + values
    )


def modexp_output(
    base_size: int, exponent_size: int, modulus_size: int, values: bytes
) -> bytes:
    """Return the MODEXP output; missing input bytes read as zero."""
    padded = values.ljust(base_size + exponent_size + modulus_size, b"\0")
    base = int.from_bytes(padded[:base_size])
    exponent = int.from_bytes(padded[base_size : base_size + exponent_size])
    modulus = int.from_bytes(padded[base_size + exponent_size :])
    result = pow(base, exponent, modulus) if modulus else 0
    return result.to_bytes(modulus_size)


def modexp_case(
    base_size: int,
    exponent_size: int,
    modulus_size: int,
    values: bytes,
    case_id: str,
) -> ParameterSet:
    """Return a successful MODEXP case with its derived output."""
    sizes = (base_size, exponent_size, modulus_size)
    return pytest.param(
        MODEXP_PRECOMPILE,
        modexp_input(*sizes, values),
        modexp_output(*sizes, values),
        id=case_id,
    )


@pytest.mark.ported_from(
    [
        "state_tests/stReturnDataTest/call_ecrec_success_empty_then_returndatasizeFiller.json",  # noqa: E501
        "state_tests/stReturnDataTest/modexp_modsize0_returndatasizeFiller.json",  # noqa: E501
    ],
)
@pytest.mark.valid_from("Byzantium")
@pytest.mark.with_all_call_opcodes
@pytest.mark.parametrize(
    "precompile, call_input, output",
    [
        # An input ECRECOVER cannot recover from still succeeds, with no
        # output.
        pytest.param(ECRECOVER_PRECOMPILE, b"", b"", id="ecrecover_empty"),
        modexp_case(1, 1, 0, b"\x01\x01", "modexp_modulus_size_0"),
        modexp_case(1, 1, 1, b"\x01\x01\x01", "modexp_modulus_size_1"),
        # The input ends early; the missing bytes read as zero.
        modexp_case(100, 100, 100, TRUNCATED_100, "modexp_modulus_size_100"),
        modexp_case(256, 256, 256, TRUNCATED_256, "modexp_modulus_size_256"),
        # Unaffordable on every fork, and over the EIP-7823 length limit.
        pytest.param(
            MODEXP_PRECOMPILE,
            modexp_input(1, 1, 999188, b"\x01\x01\x01"),
            None,
            id="modexp_modulus_too_large",
        ),
    ],
)
def test_returndatasize_after_precompile_call(
    state_test: StateTestFiller,
    pre: Alloc,
    prefill_buffer_call: Bytecode,
    call_opcode: Opcode,
    precompile: int,
    call_input: bytes,
    output: bytes | None,
) -> None:
    """
    Call a precompile, then store its result, output word and size.

    A successful call returns exactly its output, which may be empty; a
    failed call (`output` of None) returns nothing and writes no output.
    """
    target = pre.deploy_contract(
        code=prefill_buffer_call
        + Op.MSTORE(offset=OUTPUT_OFFSET, value=OUTPUT_AREA_WORD)
        + Op.CALLDATACOPY(dest_offset=0, offset=0, size=Op.CALLDATASIZE)
        + Op.SSTORE(
            key=1,
            value=call_opcode(
                address=precompile,
                args_size=Op.CALLDATASIZE,
                ret_offset=OUTPUT_OFFSET,
                ret_size=32,
            ),
        )
        + Op.SSTORE(key=2, value=Op.MLOAD(offset=OUTPUT_OFFSET))
        + Op.SSTORE(key=3, value=Op.RETURNDATASIZE)
        + Op.STOP,
        storage={1: PRESET_VALUE, 2: PRESET_VALUE, 3: PRESET_VALUE},
    )

    tx = Transaction(sender=pre.fund_eoa(), to=target, data=call_input)

    # Only the first 32 output bytes land in the output area.
    output_area = bytearray(Hash(OUTPUT_AREA_WORD))
    written = (output or b"")[:32]
    output_area[: len(written)] = written
    post = {
        target: Account(
            storage={
                1: 0 if output is None else 1,
                2: int.from_bytes(output_area),
                3: 0 if output is None else len(output),
            }
        )
    }

    state_test(pre=pre, post=post, tx=tx)
