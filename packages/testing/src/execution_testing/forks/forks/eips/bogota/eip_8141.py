"""
EIP-8141: Frame Transaction.

Add a new transaction type constructed from a series of frames,
abstractly defining validity conditions and gas payment.

https://eips.ethereum.org/EIPS/eip-8141
"""

from dataclasses import replace
from typing import Callable, Dict, List, Mapping, Sequence

from ethereum_types.numeric import Uint

from execution_testing.base_types import (
    LEANSPHINCS_VERIFIER,
    MAX_CLAIM_LENGTH,
    MIN_CLAIM_LENGTH,
    SECP256K1_VERIFIER,
    Address,
    Bytes,
    claim_length,
    encoded_size,
)
from execution_testing.base_types.conversions import BytesConvertible
from execution_testing.base_types.frame_types import FrameMode
from execution_testing.vm import OpcodeBase, Opcodes

from ....base_fork import (
    BaseFork,
    FrameEntryGasCalculator,
    FrameGasInfo,
    FrameTransactionDataFloorCostCalculator,
    FrameTransactionIntrinsicCostCalculator,
)
from ....gas_costs import GasCosts

ENTRY_POINT_ADDRESS = 0xAA
EXPIRY_VERIFIER_ADDRESS = 0x81413F0CF12E9B6A49B1D0439E081C577D57FFFF
EXPIRY_VERIFIER_BYTECODE = bytes.fromhex(
    "60083614600a575f5ffd5b5f3560c01c4211601657005b5f5ffd"
)

PROOF_FRAME_MODE = 3


class _DatalessFrame:
    """Stand-in for a frame carrying no data, no value, no frame gas."""

    data = b""
    gas_limit = 0
    state_gas_limit = 0
    value = 0
    target = None
    mode = 0
    flags = 0


_DATALESS_FRAME = _DatalessFrame()


class EIP8141(BaseFork):
    """EIP-8141 class."""

    @classmethod
    def tx_types(cls) -> List[int]:
        """Frame transactions (type 6) are introduced."""
        return super(EIP8141, cls).tx_types() + [6]

    @classmethod
    def valid_opcodes(cls) -> List[Opcodes]:
        """
        Add the frame transaction instructions. Outside a frame
        transaction they halt exceptionally.
        """
        return [
            Opcodes.APPROVE,
            Opcodes.TXPARAM,
            Opcodes.FRAMEDATALOAD,
            Opcodes.FRAMEDATACOPY,
            Opcodes.FRAMEPARAM,
            Opcodes.HASCLAIM,
        ] + super(EIP8141, cls).valid_opcodes()

    @classmethod
    def protocol_verifiers(cls) -> List[Address]:
        """
        Add the secp256k1 and leanSPHINCS protocol verifiers.

        They are not precompiles: each is valid only as the verifier of
        a proof frame, and any other message call to one halts.
        """
        return [
            SECP256K1_VERIFIER,
            LEANSPHINCS_VERIFIER,
        ] + super(EIP8141, cls).protocol_verifiers()

    @classmethod
    def frame_modes(cls) -> List[FrameMode]:
        """
        Add the four modes of a frame: `DEFAULT`, `VERIFY`, `SENDER`
        and `PROOF`.
        """
        return [
            FrameMode.DEFAULT,
            FrameMode.VERIFY,
            FrameMode.SENDER,
            FrameMode.PROOF,
        ] + super(EIP8141, cls).frame_modes()

    @classmethod
    def gas_costs(cls) -> GasCosts:
        """
        Add the frame transaction intrinsic gas constants, the cost of
        each protocol verifier and the cost of a claim that authorizes a
        call to the default code.
        """
        return replace(
            super(EIP8141, cls).gas_costs(),
            TX_FRAME_INTRINSIC=12_000,
            TX_PER_FRAME=475,
            TX_FRAME_PROOF_FLOOR_PER_BYTE=48,
            PROTOCOL_VERIFIER_SECP256K1=3_000,
            PROTOCOL_VERIFIER_LEANSPHINCS=23_500,
            DEFAULT_CODE_CALL_CLAIM=100,
        )

    @classmethod
    def opcode_gas_map(
        cls,
    ) -> Dict[OpcodeBase, int | Callable[[OpcodeBase], int]]:
        """
        Add the frame instruction gas costs.

        `FRAMEDATACOPY` follows the `CALLDATACOPY`
        shape: the opcode instance must carry copy-size and memory-size
        metadata. `APPROVE` follows the `REVERT` shape: only its
        return-data region's memory expansion is charged. `HASCLAIM`
        copies its claim slice the same way when its `data_size` is the
        length of a claim, and otherwise charges only its base cost.
        """
        gas_costs = cls.gas_costs()
        memory_expansion_calculator = cls.memory_expansion_gas_calculator()
        base_map = super(EIP8141, cls).opcode_gas_map()
        claim_copy_gas = cls._with_memory_expansion(
            cls._with_data_copy(gas_costs.VERY_LOW, gas_costs),
            memory_expansion_calculator,
        )

        def hasclaim_gas(opcode: OpcodeBase) -> int:
            length = opcode.metadata["data_size"]
            if MIN_CLAIM_LENGTH <= length <= MAX_CLAIM_LENGTH:
                return claim_copy_gas(opcode)
            return gas_costs.VERY_LOW

        return {
            **base_map,
            Opcodes.TXPARAM: gas_costs.BASE,
            Opcodes.FRAMEDATALOAD: gas_costs.VERY_LOW,
            Opcodes.FRAMEPARAM: gas_costs.BASE,
            Opcodes.HASCLAIM: hasclaim_gas,
            Opcodes.FRAMEDATACOPY: cls._with_memory_expansion(
                cls._with_data_copy(gas_costs.VERY_LOW, gas_costs),
                memory_expansion_calculator,
            ),
            Opcodes.APPROVE: cls._with_memory_expansion(
                0, memory_expansion_calculator
            ),
        }

    @classmethod
    def _frame_transaction_charged_bytes(
        cls,
        frames: Sequence[FrameGasInfo],
    ) -> List[Bytes]:
        """
        Return the `data` of each frame, as priced as calldata.

        The canonical signature hash commits only to the length of the
        proof in a `PROOF` frame's data, so it stands in as that many
        non-zero bytes, and the frame need not be signed yet.
        """
        charged_bytes = []
        for frame in frames:
            data = Bytes(frame.data)
            if int(frame.mode) == PROOF_FRAME_MODE:
                end = claim_length(data)
                proof_length = len(data) - end
                data = Bytes(data[:end] + b"\xff" * proof_length)
            charged_bytes.append(data)
        return charged_bytes

    @classmethod
    def _frame_list(
        cls, frames: Sequence[FrameGasInfo] | int
    ) -> Sequence[FrameGasInfo]:
        """
        Return the frames as a sequence: an integer stands for that
        many frames carrying no data and no frame gas.
        """
        if isinstance(frames, int):
            return (_DATALESS_FRAME,) * frames
        return frames

    @classmethod
    def _frame_transaction_base_cost(
        cls,
        frames: Sequence[FrameGasInfo],
        sender: BytesConvertible | None,
    ) -> int:
        """
        Return the costs a frame transaction always pays regardless of
        execution: the base cost, the per-frame cost, and the value
        transfer cost of each value-bearing frame whose explicit target
        differs from the sender.
        """
        gas_costs = cls.gas_costs()
        value_transfer_cost = 0
        for frame in frames:
            if int(frame.value) == 0 or frame.target is None:
                continue
            assert sender is not None, (
                "sender is required to price a value-bearing frame "
                "with an explicit target"
            )
            if Bytes(frame.target) != Bytes(sender):
                value_transfer_cost += gas_costs.TX_VALUE_COST
        return (
            gas_costs.TX_FRAME_INTRINSIC
            + len(frames) * gas_costs.TX_PER_FRAME
            + value_transfer_cost
        )

    @classmethod
    def _frame_encoded_size(cls, frame: FrameGasInfo) -> int:
        """
        Return the length of the frame's RLP encoding in the transaction
        payload, `[mode, flags, target, [execution, state], value, data]`.
        """
        target = b"" if frame.target is None else bytes(Bytes(frame.target))
        return encoded_size(
            [
                Uint(int(frame.mode)),
                Uint(int(frame.flags)),
                target,
                [Uint(int(frame.gas_limit)), Uint(int(frame.state_gas_limit))],
                Uint(int(frame.value)),
                bytes(Bytes(frame.data)),
            ]
        )

    @classmethod
    def _frame_protocol_proof_size(cls, frame: FrameGasInfo) -> int:
        """
        Return the length of the proof a `PROOF` frame hands its own
        target when that target is the secp256k1 or the leanSPHINCS
        protocol verifier, and zero for any other frame.

        These are named rather than read from `protocol_verifiers()`: an
        EIP that adds a protocol verifier specifies its own proof floor.
        """
        if int(frame.mode) != PROOF_FRAME_MODE or frame.target is None:
            return 0
        proof_floor_verifiers = {
            bytes(SECP256K1_VERIFIER),
            bytes(LEANSPHINCS_VERIFIER),
        }
        if bytes(Address(frame.target)) not in proof_floor_verifiers:
            return 0
        data = Bytes(frame.data)
        return len(data) - claim_length(data)

    @classmethod
    def frame_transaction_data_floor_cost_calculator(
        cls,
    ) -> FrameTransactionDataFloorCostCalculator:
        """
        Frame transaction data floor cost is introduced.

        Every byte of every encoded frame counts at the floor price of
        a non-zero byte, on top of the base cost, except the proof a
        `PROOF` frame hands a protocol verifier it names, which counts
        at the proof floor price. The per-frame and value transfer costs
        stay out of the floor.
        """
        gas_costs = cls.gas_costs()
        floor_per_byte = 4 * gas_costs.TX_DATA_TOKEN_FLOOR
        proof_floor_per_byte = gas_costs.TX_FRAME_PROOF_FLOOR_PER_BYTE

        def fn(*, frames: Sequence[FrameGasInfo]) -> int:
            content_bytes = sum(
                cls._frame_encoded_size(frame) for frame in frames
            )
            proof_bytes = sum(
                cls._frame_protocol_proof_size(frame) for frame in frames
            )
            return (
                gas_costs.TX_FRAME_INTRINSIC
                + (content_bytes - proof_bytes) * floor_per_byte
                + proof_bytes * proof_floor_per_byte
            )

        return fn

    @classmethod
    def frame_entry_gas_calculator(cls) -> FrameEntryGasCalculator:
        """
        Frame entry gas is introduced.

        A frame executing its target's code charges the target's warm
        or cold access at entry, and the warm or cold access of the
        delegate when the target carries an EIP-7702 delegation
        designation. A value transfer reviving a dead account charges
        the account creation — ``gas_costs().NEW_ACCOUNT`` — to the
        frame's state gas budget, outside this calculator's execution
        gas result.
        """
        gas_costs = cls.gas_costs()

        def fn(
            *,
            target_warm: bool = False,
            delegated: bool = False,
            delegation_warm: bool = False,
        ) -> int:
            gas = (
                gas_costs.WARM_ACCESS
                if target_warm
                else gas_costs.COLD_ACCOUNT_ACCESS
            )
            if delegated:
                gas += (
                    gas_costs.WARM_ACCESS
                    if delegation_warm
                    else gas_costs.COLD_ACCOUNT_ACCESS
                )
            return gas

        return fn

    @classmethod
    def frame_transaction_intrinsic_cost_calculator(
        cls,
    ) -> FrameTransactionIntrinsicCostCalculator:
        """
        Frame transaction intrinsic cost is introduced.

        The intrinsic cost is the base cost, the per-frame cost, the
        value transfer cost of each qualifying value-bearing frame, and
        the calldata cost of the frames' data, proofs priced by their
        length. The transaction's derived gas
        limit is the larger of the intrinsic cost plus the frame gas
        limits in both dimensions and the calldata floor anchor plus
        the frame state gas limits.
        """
        calldata_gas_calculator = cls.calldata_gas_calculator()
        floor_cost_calculator = (
            cls.frame_transaction_data_floor_cost_calculator()
        )

        def fn(
            *,
            frames: Sequence[FrameGasInfo] | int,
            sender: BytesConvertible | None = None,
            return_cost_deducted_prior_execution: bool = False,
        ) -> int:
            frame_list = cls._frame_list(frames)
            intrinsic_cost = cls._frame_transaction_base_cost(
                frame_list, sender
            ) + sum(
                calldata_gas_calculator(data=data)
                for data in cls._frame_transaction_charged_bytes(frame_list)
            )

            if return_cost_deducted_prior_execution:
                return intrinsic_cost

            total_state_gas = sum(
                int(frame.state_gas_limit) for frame in frame_list
            )
            standard_gas_limit = (
                intrinsic_cost
                + sum(int(frame.gas_limit) for frame in frame_list)
                + total_state_gas
            )
            return max(
                standard_gas_limit,
                floor_cost_calculator(frames=frame_list) + total_state_gas,
            )

        return fn

    @classmethod
    def pre_allocation(cls) -> Mapping:
        """Pre-allocate the expiry verifier contract."""
        return {
            EXPIRY_VERIFIER_ADDRESS: {
                "nonce": 1,
                "code": EXPIRY_VERIFIER_BYTECODE,
            }
        } | super(EIP8141, cls).pre_allocation()  # type: ignore

    @classmethod
    def pre_allocation_blockchain(cls) -> Mapping:
        """Pre-allocate the expiry verifier contract."""
        return {
            EXPIRY_VERIFIER_ADDRESS: {
                "nonce": 1,
                "code": EXPIRY_VERIFIER_BYTECODE,
            }
        } | super(EIP8141, cls).pre_allocation_blockchain()  # type: ignore
