"""
Execute the frames of an [EIP-8141] frame transaction.

Where a regular transaction describes a single top-level call, a frame
transaction describes a list of frames that `process_frames` executes
in order, each as its own top-level call with a fresh gas meter
holding the frame's gas limits. The frames share the transaction's
state, a `FrameJournal` of the effects accrued across frames, and
the approval context that the `APPROVE` instruction advances.

[EIP-8141]: https://eips.ethereum.org/EIPS/eip-8141
"""

from dataclasses import dataclass, replace
from typing import List, Optional, Set, Tuple, final

from ethereum_types.bytes import Bytes, Bytes32
from ethereum_types.numeric import U256, Uint

from ethereum.crypto.hash import Hash32
from ethereum.state import EMPTY_CODE_HASH, Address

from ..blocks import FrameReceipt, GasUsed, Log
from ..exceptions import FrameTransactionExecutionError
from ..fork_types import ExecutionGas, StateGas
from ..state_tracker import (
    TransactionState,
    copy_tx_state,
    get_account,
    get_code,
    restore_tx_state,
)
from ..transactions.frame_transaction import (
    APPROVE_SCOPE_MASK,
    Frame,
    FrameFlag,
    FrameMode,
    FrameStatus,
    encode_claim,
    proves_claim,
    resolve_claim,
    resolve_frame_target,
)
from . import (
    FRAME_ENTRY_POINT,
    BlockEnvironment,
    Evm,
    TransactionEnvironment,
    attempt_approval,
    copy_frame_context,
    restore_frame_context,
)
from .eoa_delegation import is_valid_delegation, resolve_delegated_code_address
from .exceptions import ExceptionalHalt
from .gas import (
    GasCosts,
    GasMeter,
    charge_gas_from_meter,
    forfeit_remaining_gas,
    restore_state_gas,
    tx_state_gas_used,
)
from .interpreter import (
    TransactionOutput,
    charge_value_transfer_to_non_alive_account,
    process_call,
)
from .precompiled_contracts.mapping import PRE_COMPILED_CONTRACTS
from .protocol_verifiers import SECP256K1_VERIFIER_ADDRESS, address_key
from .protocol_verifiers.mapping import PROTOCOL_VERIFIERS
from .runtime import get_valid_jump_destinations


@final
@dataclass
class FrameJournal:
    """
    Effects accrued across the frames of a frame transaction.

    Each finished frame's contributions are incorporated here: the
    warm journal that successful frames feed, and the refunds and
    scheduled deletions that settle the transaction once the last
    frame has run. The gas used settles from the frames' gas meters
    instead. When an atomic batch opens, a copy of the journal joins
    the batch's rollback point; unrolling the batch resumes from that
    copy.
    """

    warm_addresses: Set[Address]
    """
    Addresses left warm for later frames by successful frames.
    """

    warm_storage_keys: Set[Tuple[Address, Bytes32]]
    """
    Storage keys left warm for later frames by successful frames.
    """

    refund_counter: int
    """
    Refunds accrued by successful frames.
    """

    accounts_to_delete: Set[Address]
    """
    Accounts scheduled for deletion by successful frames.
    """


def copy_frame_journal(journal: FrameJournal) -> FrameJournal:
    """
    Return an independent copy of the journal, safe to keep as a
    rollback point while the original continues to accrue.
    """
    return FrameJournal(
        warm_addresses=set(journal.warm_addresses),
        warm_storage_keys=set(journal.warm_storage_keys),
        refund_counter=journal.refund_counter,
        accounts_to_delete=set(journal.accounts_to_delete),
    )


@final
@dataclass
class AtomicBatch:
    """
    Rollback point captured when an atomic batch opens.

    A frame carrying the atomic batch flag opens a batch that runs up
    to and including the next frame without the flag. When a batch
    frame fails, `unroll_atomic_batch` restores everything captured
    here: the transaction state and the frame journal.
    """

    first_frame_index: Uint
    """
    Index of the frame that opened the batch.
    """

    state_snapshot: TransactionState
    """
    Copy of the transaction state taken before the batch began.
    """

    journal: FrameJournal
    """
    Copy of the frame journal taken before the batch began.
    """


@final
@dataclass
class FrameOutcome:
    """
    Reduced outcome of a single frame.

    A finished frame's EVM is read once and immediately reduced to
    this record: the consensus receipt entry, plus the refunds and
    scheduled deletions the frame contributes to the transaction's
    settlement. The gas it used settles from its gas meter.
    """

    receipt: FrameReceipt
    """
    The frame's receipt entry.
    """

    refund_counter: int
    """
    Refunds the frame accrued; zero unless the frame succeeded.
    """

    accounts_to_delete: Set[Address]
    """
    Accounts the frame scheduled for deletion; empty unless the frame
    succeeded.
    """


def incorporate_frame_outcome(
    journal: FrameJournal, outcome: FrameOutcome
) -> None:
    """
    Incorporate a finished frame's settlement quantities into the
    journal.

    The frame's warm accesses are not carried on the outcome:
    `execute_frame` commits them into the journal only when the frame
    succeeds.
    """
    journal.refund_counter += outcome.refund_counter
    journal.accounts_to_delete |= outcome.accounts_to_delete


def make_frame_gas_meter(frame: Frame) -> GasMeter:
    """
    Make the gas meter a frame starts with.

    The frame boundary takes the place of [EIP-8037]'s transaction
    boundary: the frame's execution gas limit is its execution gas grant
    and its state gas limit is its state gas reservoir. State charges
    draw from the reservoir first and spill into the execution gas.

    [EIP-8037]: https://eips.ethereum.org/EIPS/eip-8037
    """
    state_gas_reservoir = StateGas(Uint(frame.gas_limits.state))
    return GasMeter(
        gas_left=ExecutionGas(Uint(frame.gas_limits.execution)),
        state_gas_left=state_gas_reservoir,
        state_gas_baseline=state_gas_reservoir,
    )


def frame_state_gas_used(frame: Frame, gas_meter: GasMeter) -> int:
    """
    Return the net state gas a finished frame used; negative when the
    frame refilled more than it charged, by clearing storage slots that
    earlier frames created.
    """
    return tx_state_gas_used(gas_meter, StateGas(Uint(frame.gas_limits.state)))


def frame_gas_used(frame: Frame, gas_meter: GasMeter) -> GasUsed:
    """
    Return the gas usage a finished frame's receipt reports.

    The execution gas that paid for state gas counts as state gas, and
    a frame that refilled more state gas than it charged reports zero.
    """
    return GasUsed(
        execution=(
            Uint(frame.gas_limits.execution)
            - Uint(gas_meter.gas_left)
            - Uint(gas_meter.state_gas_spilled)
        ),
        state=Uint(max(frame_state_gas_used(frame, gas_meter), 0)),
    )


def unroll_atomic_batch(
    tx_env: TransactionEnvironment,
    batch: AtomicBatch,
    gas_meters: List[GasMeter],
) -> FrameJournal:
    """
    Unroll a failed atomic batch.

    The transaction state is restored to the condition immediately
    before the batch began, and the state gas of every executed batch
    frame is rolled back with it, as if the frame had reverted. The
    frames' receipts keep their status and execution gas, with their
    logs emptied and their state gas zeroed. Return the batch's journal
    copy for the frame loop to continue from.

    The approval context needs no rollback: static validity bans
    approval scopes on batch frames.
    """
    frame_context = tx_env.frame_context
    assert frame_context is not None
    receipts = frame_context.frame_receipts

    restore_tx_state(tx_env.state, batch.state_snapshot)

    for index in range(int(batch.first_frame_index), len(receipts)):
        restore_state_gas(gas_meters[index])
        receipts[index] = replace(
            receipts[index],
            gas_used=frame_gas_used(
                frame_context.tx.frames[index], gas_meters[index]
            ),
            logs=(),
        )

    return batch.journal


def create_evm_from_frame(
    block_env: BlockEnvironment,
    tx_env: TransactionEnvironment,
    frame: Frame,
    resolved_target: Address,
    gas_meter: GasMeter,
    accessed_addresses: Set[Address],
    accessed_storage_keys: Set[Tuple[Address, Bytes32]],
) -> Evm:
    """
    Build a frame's top-level EVM.

    The access sets arrive from `execute_frame`, which seeded them
    from the journal shared across frames and charged the resolved
    target's warm or cold access into them at frame entry. Charged
    here are the frame's remaining entry costs: the state gas for a
    value transfer reviving a dead account, and the access for
    resolving an EIP-7702 delegation — after the caller's balance check
    and before the frame's code executes. A charge the frame's gas
    meter cannot cover raises instead of building the EVM, failing the
    frame.
    """
    charge_value_transfer_to_non_alive_account(
        tx_env.state, gas_meter, resolved_target, frame.value
    )

    code_address, disable_precompiles = resolve_delegated_code_address(
        tx_env.state, gas_meter, accessed_addresses, resolved_target
    )

    code = get_code(
        tx_env.state,
        get_account(tx_env.state, code_address).code_hash,
    )

    ## Build the frame
    return Evm(
        # Context
        block_env=block_env,
        tx_env=tx_env,
        parent_evm=None,
        depth=Uint(0),
        # Call Parameters
        caller=tx_env.origin,
        current_target=resolved_target,
        value=frame.value,
        call_data=frame.data,
        should_transfer_value=True,
        is_static=frame.mode == FrameMode.VERIFY,
        disable_precompiles=disable_precompiles,
        # Code
        code_address=code_address,
        code=code,
        valid_jump_destinations=get_valid_jump_destinations(code),
        # Machine State
        gas_meter=gas_meter,
        pc=Uint(0),
        stack=[],
        memory=bytearray(),
        return_data=b"",
        # Accrued Effects
        logs=(),
        accounts_to_delete=set(),
        accessed_addresses=accessed_addresses,
        accessed_storage_keys=accessed_storage_keys,
        # Outcome
        running=True,
        output=b"",
        error=None,
    )


def proves_default_code_signature(
    tx_env: TransactionEnvironment,
    frame: Frame,
) -> bool:
    """
    Check whether the transaction proves the secp256k1 signature of a
    `VERIFY` frame's resolved target over the canonical signature hash.

    The frame's data must be empty, and the transaction must prove, under
    the secp256k1 protocol verifier, the claim of the resolved target,
    left-padded, as `key` and the canonical signature hash as `msg`, as
    `HASCLAIM` tests it (see `proves_claim`). The default code checks the
    32-byte signature hash, not the 40-byte one.
    """
    frame_context = tx_env.frame_context
    assert frame_context is not None
    tx = frame_context.tx

    if len(frame.data) != 0:
        return False

    signature_hash = frame_context.signature_hash_40[: Hash32.LENGTH]
    claim = encode_claim(
        address_key(resolve_frame_target(tx, frame)), signature_hash
    )
    return proves_claim(
        tx,
        frame_context.signature_hash_40,
        verifier=Bytes32(address_key(SECP256K1_VERIFIER_ADDRESS)),
        claim=claim,
    )


def execute_default_verify_code(
    tx_env: TransactionEnvironment,
    frame: Frame,
    gas_meter: GasMeter,
) -> FrameStatus:
    """
    Execute the protocol default code of a `VERIFY` frame whose
    resolved target has no code, returning the frame's status.

    The default code draws no execution gas of its own: the frame's
    only execution charge is the resolved target's access, taken by
    `execute_frame` at frame entry. It can consume state gas through
    `APPROVE`, when incrementing the nonce creates the sender
    account; a gas meter that cannot cover that charge raises, halting
    the frame exceptionally.

    The default code approves the scope allowed by the frame's flags,
    provided the transaction proves the resolved target's secp256k1
    signature over the canonical signature hash (see
    `proves_default_code_signature`). Anything else reverts the frame —
    which, for a `VERIFY` frame, invalidates the transaction.
    """
    allowed_scope = frame.flags & APPROVE_SCOPE_MASK
    # The frame is not allowed to approve anything.
    if not allowed_scope:
        return FrameStatus.FAILURE

    if not proves_default_code_signature(tx_env, frame):
        return FrameStatus.FAILURE

    if not attempt_approval(tx_env, gas_meter, allowed_scope):
        return FrameStatus.FAILURE

    return FrameStatus.SUCCESS


def verify_claim(
    block_env: BlockEnvironment,
    tx_env: TransactionEnvironment,
    frame: Frame,
    gas_meter: GasMeter,
) -> bool:
    """
    Evaluate a proof frame's verifier, returning whether its claim holds.

    The input is the claim, as `resolve_claim` returns it with both length
    bytes, followed by the proof. A protocol verifier is evaluated
    natively: if the frame's gas does not cover the verifier's cost, the
    claim fails without verification, and otherwise it holds if the
    verifier accepts the input. A protocol verifier does not enter the
    block access list. Any other verifier is called in the pure context;
    its claim holds if the call succeeds, whatever it returns.

    The frame has its own access sets, holding only the precompiles and
    the protocol verifiers, so a contract verifier is always charged cold
    and nothing stays warm for later frames. A verifier that is a
    precompile, has no code, or has a delegation indicator, fails.
    """
    frame_context = tx_env.frame_context
    assert frame_context is not None
    tx = frame_context.tx
    verifier = resolve_frame_target(tx, frame)

    accessed_addresses: Set[Address] = set(PRE_COMPILED_CONTRACTS.keys())
    accessed_addresses.update(PROTOCOL_VERIFIERS.keys())
    accessed_storage_keys: Set[Tuple[Address, Bytes32]] = set()

    try:
        if verifier in accessed_addresses:
            charge_gas_from_meter(gas_meter, GasCosts.WARM_ACCESS)
        else:
            charge_gas_from_meter(gas_meter, GasCosts.COLD_ACCOUNT_ACCESS)
            accessed_addresses.add(verifier)
    except ExceptionalHalt:
        return False

    claim = resolve_claim(frame.data, frame_context.signature_hash_40)
    verifier_input = claim + frame.data[len(claim) :]

    if verifier in PROTOCOL_VERIFIERS:
        protocol_verifier = PROTOCOL_VERIFIERS[verifier]
        try:
            charge_gas_from_meter(gas_meter, protocol_verifier.gas_cost)
        except ExceptionalHalt:
            return False
        return protocol_verifier.verify(verifier_input)

    if verifier in PRE_COMPILED_CONTRACTS:
        return False

    code = get_code(
        tx_env.state, get_account(tx_env.state, verifier).code_hash
    )
    if len(code) == 0:
        return False
    if is_valid_delegation(code):
        return False

    evm = Evm(
        # Context
        block_env=block_env,
        tx_env=tx_env,
        parent_evm=None,
        depth=Uint(0),
        # Call Parameters
        caller=FRAME_ENTRY_POINT,
        current_target=verifier,
        value=U256(0),
        call_data=verifier_input,
        should_transfer_value=False,
        is_static=True,
        disable_precompiles=False,
        # Code
        code_address=verifier,
        code=code,
        valid_jump_destinations=get_valid_jump_destinations(code),
        # Machine State
        gas_meter=gas_meter,
        pc=Uint(0),
        stack=[],
        memory=bytearray(),
        return_data=b"",
        # Accrued Effects
        logs=(),
        accounts_to_delete=set(),
        accessed_addresses=accessed_addresses,
        accessed_storage_keys=accessed_storage_keys,
        # Outcome
        running=True,
        output=b"",
        error=None,
    )
    process_call(evm)
    return evm.error is None


def fail_frame_at_entry(
    frame: Frame, gas_meter: GasMeter, halted: bool
) -> FrameOutcome:
    """
    Settle a frame that fails before its code runs and reduce its
    outcome.

    The frame's state gas is rolled back, and an exceptional halt also
    consumes its remaining execution gas.
    """
    restore_state_gas(gas_meter)
    if halted:
        forfeit_remaining_gas(gas_meter)
    return FrameOutcome(
        receipt=FrameReceipt(
            status=FrameStatus.FAILURE,
            gas_used=frame_gas_used(frame, gas_meter),
            logs=(),
        ),
        refund_counter=0,
        accounts_to_delete=set(),
    )


def execute_frame(
    block_env: BlockEnvironment,
    tx_env: TransactionEnvironment,
    frame: Frame,
    gas_meter: GasMeter,
    journal: FrameJournal,
) -> FrameOutcome:
    """
    Run a single frame as a top-level call and reduce its outcome.

    Every frame is charged its resolved target's warm or cold access
    at frame entry, from its own execution gas budget, before
    anything else: resolving the target's code is how the protocol
    dispatches the frame. A `VERIFY` frame whose resolved target has
    no code then runs the protocol default code instead of an EVM,
    unless that target is a precompile, which dispatches in every
    mode, or a protocol verifier, which halts the frame exceptionally
    in every mode: only a proof frame, which `verify_claim` evaluates
    instead, may target one. As with an ordinary `CALL`, a caller that
    cannot cover the transferred value reverts the frame, consuming the
    gas charged so far.

    The frame leaves `gas_meter` settled: a failing frame's state gas,
    the frame-entry charge included, is rolled back, and an exceptional
    halt then consumes the remaining execution gas. The frame's receipt
    reports its usage off that meter (see `frame_gas_used`), so a failed
    frame reports zero state gas.

    On success the frame's accesses are committed back to the
    journal's warm sets — the resolved target included, which is what
    keeps a payer warm for later frames — and a failed frame's
    accesses are discarded, so nothing it touched stays warm.
    """
    frame_context = tx_env.frame_context
    assert frame_context is not None
    tx = frame_context.tx
    tx_state = tx_env.state
    resolved_target = resolve_frame_target(tx, frame)

    ## Warm up the frame's access sets
    accessed_addresses: Set[Address] = set(journal.warm_addresses)
    accessed_addresses.add(block_env.coinbase)
    accessed_addresses.update(PRE_COMPILED_CONTRACTS.keys())
    accessed_storage_keys = set(journal.warm_storage_keys)

    ## Charge the resolved target's access
    try:
        if resolved_target in accessed_addresses:
            charge_gas_from_meter(gas_meter, GasCosts.WARM_ACCESS)
        else:
            charge_gas_from_meter(gas_meter, GasCosts.COLD_ACCOUNT_ACCESS)
            accessed_addresses.add(resolved_target)
    except ExceptionalHalt:
        return fail_frame_at_entry(frame, gas_meter, halted=True)

    target_account = get_account(tx_state, resolved_target)
    if (
        frame.mode == FrameMode.VERIFY
        and resolved_target not in PROTOCOL_VERIFIERS
        and resolved_target not in PRE_COMPILED_CONTRACTS
        and target_account.code_hash == EMPTY_CODE_HASH
    ):
        context_snapshot = copy_frame_context(tx_env)
        try:
            status = execute_default_verify_code(tx_env, frame, gas_meter)
        except ExceptionalHalt:
            # The sender-creation charge halted `APPROVE`, which leaves
            # no approval effects.
            restore_frame_context(tx_env, context_snapshot)
            return fail_frame_at_entry(frame, gas_meter, halted=True)
        if status == FrameStatus.SUCCESS:
            journal.warm_addresses.update(accessed_addresses)
        return FrameOutcome(
            receipt=FrameReceipt(
                status=status,
                gas_used=frame_gas_used(frame, gas_meter),
                logs=(),
            ),
            refund_counter=0,
            accounts_to_delete=set(),
        )

    if frame.value != U256(0):
        caller_balance = get_account(tx_state, tx_env.origin).balance
        if caller_balance < frame.value:
            return fail_frame_at_entry(frame, gas_meter, halted=False)

    try:
        evm = create_evm_from_frame(
            block_env,
            tx_env,
            frame,
            resolved_target,
            gas_meter,
            accessed_addresses,
            accessed_storage_keys,
        )
    except ExceptionalHalt:
        return fail_frame_at_entry(frame, gas_meter, halted=True)

    # The reservoir baseline is the frame's state gas limit, so a failing
    # call rolls the frame-entry charge back with its own.
    process_call(evm)

    if evm.error is None:
        status = FrameStatus.SUCCESS
        logs = evm.logs
        accounts_to_delete = set(evm.accounts_to_delete)
        journal.warm_addresses.update(evm.accessed_addresses)
        journal.warm_storage_keys.update(evm.accessed_storage_keys)
    else:
        status = FrameStatus.FAILURE
        logs = ()
        accounts_to_delete = set()

    return FrameOutcome(
        receipt=FrameReceipt(
            status=status,
            gas_used=frame_gas_used(frame, gas_meter),
            logs=logs,
        ),
        refund_counter=gas_meter.refund_counter,
        accounts_to_delete=accounts_to_delete,
    )


def process_frames(
    block_env: BlockEnvironment,
    tx_env: TransactionEnvironment,
) -> TransactionOutput:
    """
    Execute the frames of a frame transaction in order.

    Each frame runs against a fresh gas meter holding its declared
    limits. Unused gas is not available to later frames. Between frames
    the transient storage is discarded and the environment's origin is
    rebound to the caller of the frame about to run.

    A failing frame of an atomic batch unrolls the batch, and the
    remaining batch frames are skipped.

    Both gas dimensions settle from the frames' final gas meters: a
    skipped frame's still holds its full limits, and a batch unroll
    rolls the meters of the batch's frames back. The receipts cannot
    settle the state dimension, because they report a frame that
    refilled more than it charged as zero.

    A `PROOF` frame evaluates its verifier through `verify_claim`, and
    is charged its full execution budget.

    Unlike `process_top_level`, this flow can invalidate the whole
    transaction: a proof frame's claim not holding, a `VERIFY` frame
    reverting, a `SENDER` frame before execution approval, or no frame
    having approved payment by the end raises
    `FrameTransactionExecutionError`.
    """
    frame_context = tx_env.frame_context
    assert frame_context is not None
    assert tx_env.top_level_context is None

    tx = frame_context.tx
    tx_state = tx_env.state

    journal = FrameJournal(
        warm_addresses={tx.sender},
        warm_storage_keys=set(),
        refund_counter=0,
        accounts_to_delete=set(),
    )

    gas_meters: List[GasMeter] = []
    open_batch: Optional[AtomicBatch] = None
    skip_batch = False

    for index, frame in enumerate(tx.frames):
        frame_context.current_frame_index = Uint(index)
        gas_meter = make_frame_gas_meter(frame)
        gas_meters.append(gas_meter)
        has_batch_flag = FrameFlag.ATOMIC_BATCH in frame.flags

        if has_batch_flag and open_batch is None:
            open_batch = AtomicBatch(
                first_frame_index=Uint(index),
                state_snapshot=copy_tx_state(tx_state),
                journal=copy_frame_journal(journal),
            )

        if skip_batch:
            # A frame of a failed atomic batch never executes: its
            # untouched gas meter makes its limits count as unused.
            frame_context.frame_receipts.append(
                FrameReceipt(
                    status=FrameStatus.SKIPPED,
                    gas_used=frame_gas_used(frame, gas_meter),
                    logs=(),
                )
            )
            if not has_batch_flag:
                open_batch = None
                skip_batch = False
            continue

        if (
            frame.mode == FrameMode.SENDER
            and not frame_context.sender_approved
        ):
            raise FrameTransactionExecutionError(
                "SENDER frame before execution approval"
            )

        # Transient storage is discarded between frames.
        tx_state.transient_storage.clear()

        # The ORIGIN opcode returns the frame's caller at every call
        # depth.
        if frame.mode == FrameMode.SENDER:
            tx_env.origin = tx.sender
        else:
            tx_env.origin = FRAME_ENTRY_POINT

        if frame.mode == FrameMode.PROOF:
            if not verify_claim(block_env, tx_env, frame, gas_meter):
                raise FrameTransactionExecutionError(
                    "proof frame claim does not hold"
                )
            # A proof frame is charged its full execution budget, so its
            # usage does not depend on the proof.
            forfeit_remaining_gas(gas_meter)
            frame_context.frame_receipts.append(
                FrameReceipt(
                    status=FrameStatus.SUCCESS,
                    gas_used=frame_gas_used(frame, gas_meter),
                    logs=(),
                )
            )
            continue

        outcome = execute_frame(block_env, tx_env, frame, gas_meter, journal)
        receipt = outcome.receipt

        if (
            frame.mode == FrameMode.VERIFY
            and receipt.status == FrameStatus.FAILURE
        ):
            raise FrameTransactionExecutionError("VERIFY frame failed")

        incorporate_frame_outcome(journal, outcome)
        frame_context.frame_receipts.append(receipt)

        terminates_batch = open_batch is not None and not has_batch_flag
        if receipt.status == FrameStatus.FAILURE and open_batch is not None:
            journal = unroll_atomic_batch(tx_env, open_batch, gas_meters)
            if terminates_batch:
                open_batch = None
            else:
                skip_batch = True
        elif terminates_batch:
            open_batch = None

    if frame_context.payer is None:
        raise FrameTransactionExecutionError("no frame approved gas payment")

    logs: Tuple[Log, ...] = ()
    for receipt in frame_context.frame_receipts:
        logs += receipt.logs

    gas_left = ExecutionGas(Uint(0))
    state_gas_left = StateGas(Uint(0))
    state_gas_used = 0
    for frame, gas_meter in zip(tx.frames, gas_meters, strict=True):
        gas_left += gas_meter.gas_left
        state_gas_left += gas_meter.state_gas_left
        state_gas_used += frame_state_gas_used(frame, gas_meter)

    return TransactionOutput(
        gas_left=gas_left,
        refund_counter=U256(journal.refund_counter),
        logs=logs,
        accounts_to_delete=journal.accounts_to_delete,
        error=None,
        return_data=Bytes(b""),
        state_gas_left=state_gas_left,
        state_gas_used=state_gas_used,
    )
