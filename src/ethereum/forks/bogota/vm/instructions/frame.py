"""
Implementations of the EVM instructions defined only during the
execution of an [EIP-8141] frame transaction. Executing any of them in
the context of any other transaction type results in an exceptional
halt.

[EIP-8141]: https://eips.ethereum.org/EIPS/eip-8141
"""

from typing import final

from ethereum_types.bytes import Bytes
from ethereum_types.enum import UintEnum
from ethereum_types.numeric import U256, Uint

from ethereum.utils.numeric import ceil32

from ...fork_types import ExecutionGas
from ...transactions.frame_transaction import (
    APPROVE_SCOPE_MASK,
    CLAIM_LENGTHS_SIZE,
    MAX_CLAIM_FIELD_LENGTH,
    MIN_CLAIM_FIELD_LENGTH,
    FrameFlag,
    FrameMode,
    proves_claim,
    resolve_frame_target,
)
from ...vm.memory import buffer_read, memory_read_bytes, memory_write
from .. import Evm, FrameContext, attempt_approval
from ..exceptions import InvalidParameter, Revert
from ..gas import GasCosts, calculate_gas_extend_memory, charge_gas
from ..stack import pop, push


@final
class TransactionParameter(UintEnum):
    """
    Values of the `TXPARAM` parameter operand.
    """

    TYPE = Uint(0x00)
    NONCE = Uint(0x01)
    SENDER = Uint(0x02)
    MAX_PRIORITY_FEE_PER_GAS = Uint(0x03)
    MAX_FEE = Uint(0x04)
    BLOB_COUNT = Uint(0x07)
    SIG_HASH = Uint(0x08)
    FRAME_COUNT = Uint(0x09)
    CURRENT_FRAME_INDEX = Uint(0x0A)
    STATE_GAS_LEFT = Uint(0x0B)
    SIG_HASH_LAST32 = Uint(0x10)


@final
class FrameParameter(UintEnum):
    """
    Values of the `FRAMEPARAM` parameter operand.
    """

    RESOLVED_TARGET = Uint(0x00)
    EXECUTION_GAS_LIMIT = Uint(0x01)
    MODE = Uint(0x02)
    FLAGS = Uint(0x03)
    DATA_LENGTH = Uint(0x04)
    STATUS = Uint(0x05)
    ALLOWED_SCOPE = Uint(0x06)
    ATOMIC_BATCH = Uint(0x07)
    VALUE = Uint(0x08)
    STATE_GAS_LIMIT = Uint(0x09)
    EXECUTION_GAS_USED = Uint(0x0A)
    STATE_GAS_USED = Uint(0x0B)


def frame_transaction_context(evm: Evm) -> FrameContext:
    """
    Return the executing frame transaction's context, or exceptionally
    halt when the current transaction is not a frame transaction.
    """
    frame_context = evm.tx_env.frame_context
    if frame_context is None:
        raise InvalidParameter("not a frame transaction")
    return frame_context


def approve(evm: Evm) -> None:
    """
    Exit the current call frame successfully, updating the
    transaction-scoped approval context based on the scope operand.

    The memory region designated by the offset and length operands
    becomes the call frame's return data, following `RETURN`
    semantics — only the memory expansion is charged. A refused
    approval — an `ADDRESS` other than the frame's resolved target, a
    scope outside the frame's allowed flags, or a failed precondition
    — reverts the current call frame, not the whole frame: a caller
    that handles the revert carries on. The approval's writes
    deliberately bypass the `VERIFY` static restriction: only
    `APPROVE` may mutate state there.
    """
    # STACK
    offset = pop(evm.stack)
    length = pop(evm.stack)
    scope = pop(evm.stack)

    # GAS
    extend_memory = calculate_gas_extend_memory(evm.memory, [(offset, length)])
    charge_gas(evm, GasCosts.ZERO + extend_memory.cost)

    # OPERATION
    frame_context = frame_transaction_context(evm)
    tx = frame_context.tx
    frame = tx.frames[int(frame_context.current_frame_index)]
    resolved_target = resolve_frame_target(tx, frame)

    evm.memory += b"\x00" * extend_memory.expand_by

    # Only the frame's resolved target may approve.
    if evm.current_target != resolved_target:
        raise Revert
    # A scope with bits beyond the approval mask is never allowed.
    if scope & ~U256(APPROVE_SCOPE_MASK) != U256(0):
        raise Revert
    if not attempt_approval(evm.tx_env, FrameFlag(Uint(scope))):
        raise Revert

    evm.output = Bytes(memory_read_bytes(evm.memory, offset, length))
    evm.running = False

    # PROGRAM COUNTER
    pass


def txparam(evm: Evm) -> None:
    """
    Push transaction-scoped information of the executing frame
    transaction onto the stack, selected by the parameter operand.
    """
    # STACK
    param = pop(evm.stack)

    # GAS
    charge_gas(evm, GasCosts.OPCODE_TXPARAM)

    # OPERATION
    frame_context = frame_transaction_context(evm)
    tx = frame_context.tx

    if param == TransactionParameter.TYPE:
        # The frame transaction's type identifier.
        value = U256(0x06)
    elif param == TransactionParameter.NONCE:
        value = U256(tx.nonce)
    elif param == TransactionParameter.SENDER:
        value = U256.from_be_bytes(tx.sender)
    elif param == TransactionParameter.MAX_PRIORITY_FEE_PER_GAS:
        value = U256(tx.fees.max_priority_fee_per_gas)
    elif param == TransactionParameter.MAX_FEE:
        value = U256(tx.fees.max_fee)
    elif param == TransactionParameter.BLOB_COUNT:
        value = U256(len(tx.blob_versioned_hashes))
    elif param == TransactionParameter.SIG_HASH:
        # The canonical signature hash: the first 32 bytes of the 40-byte
        # signature hash.
        value = U256.from_be_bytes(frame_context.signature_hash_40[:32])
    elif param == TransactionParameter.FRAME_COUNT:
        value = U256(len(tx.frames))
    elif param == TransactionParameter.CURRENT_FRAME_INDEX:
        value = U256(frame_context.current_frame_index)
    elif param == TransactionParameter.STATE_GAS_LEFT:
        # State gas remaining in the executing frame's pool.
        value = U256(frame_context.state_gas_left)
    elif param == TransactionParameter.SIG_HASH_LAST32:
        # The last 32 bytes of the 40-byte signature hash, which overlap
        # the canonical signature hash in all but its first eight bytes.
        value = U256.from_be_bytes(frame_context.signature_hash_40[8:40])
    else:
        raise InvalidParameter("undefined TXPARAM parameter")

    push(evm.stack, value)

    # PROGRAM COUNTER
    evm.pc += Uint(1)


def readable_frame_data(
    frame_context: FrameContext, frame_index: U256
) -> Bytes:
    """
    Return the `data` of the chosen frame, or exceptionally halt when the
    executing frame may not read it.

    A proof frame reads no frame's data, and no frame reads the data of a
    proof frame: only its verifier receives the proof, so a proof never
    reaches the execution of another frame.
    """
    tx = frame_context.tx
    current_frame = tx.frames[int(frame_context.current_frame_index)]
    if current_frame.mode == FrameMode.PROOF:
        raise InvalidParameter("frame data read in a proof frame")
    if frame_index >= U256(len(tx.frames)):
        raise InvalidParameter("frame index out of bounds")
    frame = tx.frames[int(frame_index)]
    if frame.mode == FrameMode.PROOF:
        raise InvalidParameter("proof frame data is not readable")
    return frame.data


def framedataload(evm: Evm) -> None:
    """
    Push a word (32 bytes) of the chosen frame's data onto the stack.

    The operation semantics match `CALLDATALOAD`: bytes beyond the end
    of the frame's data read as zeroes.
    """
    # STACK
    offset = pop(evm.stack)
    frame_index = pop(evm.stack)

    # GAS
    charge_gas(evm, GasCosts.OPCODE_FRAMEDATALOAD)

    # OPERATION
    data = readable_frame_data(frame_transaction_context(evm), frame_index)

    value = buffer_read(data, offset, U256(32))
    push(evm.stack, U256.from_be_bytes(value))

    # PROGRAM COUNTER
    evm.pc += Uint(1)


def framedatacopy(evm: Evm) -> None:
    """
    Copy a portion of the chosen frame's data to memory.

    The operation semantics and gas match `CALLDATACOPY`: bytes beyond
    the end of the frame's data are copied as zeroes, and the memory
    is expanded as needed.
    """
    # STACK
    memory_offset = pop(evm.stack)
    data_offset = pop(evm.stack)
    length = pop(evm.stack)
    frame_index = pop(evm.stack)

    # GAS
    words = ceil32(Uint(length)) // Uint(32)
    copy_gas_cost = ExecutionGas(GasCosts.OPCODE_COPY_PER_WORD * words)
    extend_memory = calculate_gas_extend_memory(
        evm.memory, [(memory_offset, length)]
    )
    charge_gas(
        evm,
        GasCosts.OPCODE_FRAMEDATACOPY_BASE
        + copy_gas_cost
        + extend_memory.cost,
    )

    # OPERATION
    data = readable_frame_data(frame_transaction_context(evm), frame_index)

    evm.memory += b"\x00" * extend_memory.expand_by
    value = buffer_read(data, data_offset, length)
    memory_write(evm.memory, memory_offset, value)

    # PROGRAM COUNTER
    evm.pc += Uint(1)


def frameparam(evm: Evm) -> None:
    """
    Push frame-scoped information of the chosen frame onto the stack,
    selected by the parameter operand.

    A frame's status and gas usage are read from its receipt, which
    exists only once the frame has completed: requesting them for the
    current or a subsequent frame results in an exceptional halt. The
    receipt values are live, not final — a completed frame's state gas
    usage decreases when a later frame refills a state charge
    attributed to it, and is restored when that refill rolls back.
    """
    # STACK
    frame_index = pop(evm.stack)
    param = pop(evm.stack)

    # GAS
    charge_gas(evm, GasCosts.OPCODE_FRAMEPARAM)

    # OPERATION
    frame_context = frame_transaction_context(evm)
    tx = frame_context.tx
    if frame_index >= U256(len(tx.frames)):
        raise InvalidParameter("frame index out of bounds")
    frame = tx.frames[int(frame_index)]

    if param == FrameParameter.RESOLVED_TARGET:
        value = U256.from_be_bytes(resolve_frame_target(tx, frame))
    elif param == FrameParameter.EXECUTION_GAS_LIMIT:
        value = U256(frame.gas_limits.execution)
    elif param == FrameParameter.MODE:
        value = U256(frame.mode)
    elif param == FrameParameter.FLAGS:
        value = U256(frame.flags)
    elif param == FrameParameter.DATA_LENGTH:
        value = U256(len(frame.data))
    elif param == FrameParameter.STATUS:
        if frame_index >= U256(frame_context.current_frame_index):
            raise InvalidParameter(
                "status of the current or a subsequent frame"
            )
        receipt = frame_context.frame_receipts[int(frame_index)]
        value = U256(receipt.status)
    elif param == FrameParameter.ALLOWED_SCOPE:
        value = U256(frame.flags & APPROVE_SCOPE_MASK)
    elif param == FrameParameter.ATOMIC_BATCH:
        if FrameFlag.ATOMIC_BATCH in frame.flags:
            value = U256(1)
        else:
            value = U256(0)
    elif param == FrameParameter.VALUE:
        value = frame.value
    elif param == FrameParameter.STATE_GAS_LIMIT:
        value = U256(frame.gas_limits.state)
    elif param == FrameParameter.EXECUTION_GAS_USED:
        if frame_index >= U256(frame_context.current_frame_index):
            raise InvalidParameter(
                "gas usage of the current or a subsequent frame"
            )
        receipt = frame_context.frame_receipts[int(frame_index)]
        value = U256(receipt.gas_used.execution)
    elif param == FrameParameter.STATE_GAS_USED:
        if frame_index >= U256(frame_context.current_frame_index):
            raise InvalidParameter(
                "gas usage of the current or a subsequent frame"
            )
        receipt = frame_context.frame_receipts[int(frame_index)]
        value = U256(receipt.gas_used.state)
    else:
        raise InvalidParameter("undefined FRAMEPARAM parameter")

    push(evm.stack, value)

    # PROGRAM COUNTER
    evm.pc += Uint(1)


def hasclaim(evm: Evm) -> None:
    """
    Push 1 onto the stack if the executing frame transaction proves, under
    the verifier operand, the claim held in the memory slice given by the
    offset and length operands, and 0 otherwise.

    The slice is compared byte for byte, both length bytes included, with
    the resolved claims of the transaction's proof frames (see
    `proves_claim`): a zero message in memory is literal, not a stand-in
    for the signature hash. The verifier is compared as a whole word, so a
    verifier with any of its upper 12 bytes set matches no claim. A
    transaction is valid only if every claim holds, so 1 means that the
    verifier accepted a proof of the claim.

    A length that no encoded claim has matches no claim, reads no memory,
    and costs only the base charge. Otherwise the slice is charged per
    word and expands memory, even when no claim matches.
    """
    # STACK
    verifier = pop(evm.stack)
    offset = pop(evm.stack)
    length = pop(evm.stack)

    # GAS
    min_claim_length = CLAIM_LENGTHS_SIZE + 2 * MIN_CLAIM_FIELD_LENGTH
    max_claim_length = CLAIM_LENGTHS_SIZE + 2 * MAX_CLAIM_FIELD_LENGTH
    reads_claim = U256(min_claim_length) <= length <= U256(max_claim_length)
    if reads_claim:
        words = ceil32(Uint(length)) // Uint(32)
        claim_slices = [(offset, length)]
    else:
        words = Uint(0)
        claim_slices = []
    extend_memory = calculate_gas_extend_memory(evm.memory, claim_slices)
    charge_gas(
        evm,
        GasCosts.OPCODE_HASCLAIM
        + ExecutionGas(GasCosts.OPCODE_COPY_PER_WORD * words)
        + extend_memory.cost,
    )

    # OPERATION
    frame_context = frame_transaction_context(evm)
    evm.memory += b"\x00" * extend_memory.expand_by
    found = False
    if reads_claim:
        claim = Bytes(memory_read_bytes(evm.memory, offset, length))
        found = proves_claim(
            frame_context.tx,
            frame_context.signature_hash_40,
            verifier.to_be_bytes32(),
            claim,
        )
    push(evm.stack, U256(1) if found else U256(0))

    # PROGRAM COUNTER
    evm.pc += Uint(1)
