"""
Execute the frames of an [EIP-8141] frame transaction.

Where a regular transaction describes a single top-level call, a frame
transaction describes a list of frames that `process_frames` executes
in order, each as its own top-level call with a fresh gas meter
holding the frame's gas limit. The frames share the transaction's
state, a `FrameJournal` of the effects accrued across frames, and
the approval context that the `APPROVE` instruction advances.

[EIP-8141]: https://eips.ethereum.org/EIPS/eip-8141
"""

from dataclasses import dataclass, replace
from typing import Callable, Optional, Set, Tuple, final

from ethereum_types.bytes import Bytes, Bytes32
from ethereum_types.numeric import U256, Uint

from ethereum.crypto.hash import Hash32, Hash40
from ethereum.state import EMPTY_CODE_HASH, Address
from ethereum.trace import OpEnd, OpException, OpStart, evm_trace

from ..blocks import FrameReceipt, GasUsed, Log
from ..exceptions import FrameTransactionExecutionError
from ..fork_types import ExecutionGas, StateGas
from ..state_tracker import (
    TransactionState,
    commit_pending_delegations,
    copy_tx_state,
    get_account,
    get_code,
    is_account_alive,
    restore_tx_state,
    set_code,
    set_vouch_storage,
)
from ..transactions.frame_transaction import (
    APPROVE_SCOPE_MASK,
    DEFAULT_ACCOUNT,
    KEY_SLOT,
    MAX_CLAIM_FIELD_LENGTH,
    MIN_CLAIM_FIELD_LENGTH,
    SET_DELEGATE_DATA_LENGTH,
    SET_DELEGATE_SELECTOR,
    SET_KEY_SELECTOR,
    VOUCH_DATA_LENGTH,
    VOUCH_SELECTOR,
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
    FrameContext,
    TransactionEnvironment,
    attempt_approval,
    copy_frame_context,
    restore_frame_context,
)
from .eoa_delegation import (
    ECDSA_DISABLED_DELEGATION_MARKER,
    NULL_ADDRESS,
    is_valid_delegation,
    resolve_delegated_code_address,
)
from .exceptions import ExceptionalHalt
from .gas import (
    GasCosts,
    GasMeter,
    StateGasCosts,
    charge_frame_state_gas,
    charge_gas,
    charge_gas_from_meter,
)
from .instructions import Ops, op_implementation
from .interpreter import TransactionOutput, process_call
from .precompiled_contracts.mapping import PRE_COMPILED_CONTRACTS
from .protocol_verifiers import SECP256K1_VERIFIER_ADDRESS, address_key
from .protocol_verifiers.mapping import PROTOCOL_VERIFIERS
from .runtime import get_valid_jump_destinations
from .stack import pop, push

KEY_HEADER_LENGTH = 21
"""
Length, in bytes, of what leads a keyed account's key in its storage: the
verifier's 20-byte address and the key's length byte.
"""

DefaultCodeOperation = Callable[[Evm, Frame], FrameStatus]
"""
A part of the protocol default code: it runs for a frame on the frame's
top-level EVM, which has no code, and returns the frame's status.
"""


@final
@dataclass
class FrameJournal:
    """
    Effects accrued across the frames of a frame transaction.

    Each finished frame's contributions are incorporated here: the
    warm journal that successful frames feed, and the refunds and
    scheduled deletions that settle the transaction once the last
    frame has run. Everything gas-shaped settles from the frame
    receipts instead. When an atomic batch opens, a copy of the
    journal joins the batch's rollback point; unrolling the batch
    resumes from that copy.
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
    here: one snapshot per rollback domain — the transaction state,
    the frame context, and the frame journal.
    """

    first_frame_index: Uint
    """
    Index of the frame that opened the batch.
    """

    state_snapshot: TransactionState
    """
    Copy of the transaction state taken before the batch began.
    """

    context_snapshot: FrameContext
    """
    Copy of the frame context taken before the batch began: the
    approval fields, the receipts of the pre-batch frames — restoring
    them undoes the refills the batch's frames applied to pre-batch
    state charges — and the outstanding-charge ownership map.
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
    this record: the consensus receipt entry, plus the quantities the
    frame contributes to the transaction's settlement that the
    receipt does not carry. Everything gas-shaped is derived from the
    receipt: the frame's unused gas, in either dimension, is its
    budget less its receipt's usage.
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


def unroll_atomic_batch(
    tx_env: TransactionEnvironment,
    batch: AtomicBatch,
) -> FrameJournal:
    """
    Unroll a failed atomic batch.

    The transaction state and the frame context are restored to the
    condition immediately before the batch began — undoing, with the
    batch's state changes, the refills its frames applied to pre-batch
    receipts — and the receipts of the executed batch frames are
    re-appended keeping their status and execution gas, with their
    logs emptied and their state gas zeroed. Return the batch's
    journal copy for the frame loop to continue from; the gas the
    batch frames consumed remains charged, since their receipts keep
    it.
    """
    frame_context = tx_env.frame_context
    assert frame_context is not None

    # Static validity bans approval scopes on batch frames, so the
    # unroll can never move the approval context.
    assert frame_context.payer == batch.context_snapshot.payer
    assert (
        frame_context.sender_approved == batch.context_snapshot.sender_approved
    )

    executed_batch_receipts = frame_context.frame_receipts[
        int(batch.first_frame_index) :
    ]

    restore_tx_state(tx_env.state, batch.state_snapshot)
    restore_frame_context(tx_env, batch.context_snapshot)

    for receipt in executed_batch_receipts:
        frame_context.frame_receipts.append(
            replace(
                receipt,
                gas_used=replace(receipt.gas_used, state=Uint(0)),
                logs=(),
            )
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
    here are the frame's remaining entry costs: the access for
    resolving an EIP-7702 delegation, from the frame's own execution
    gas budget, and the state gas for a value transfer reviving a
    dead account — after the caller's balance check and before the
    frame's code executes. A charge exceeding either budget raises
    instead of building the EVM, failing the frame.

    A keyed account's indicator is not followed (see
    `is_keyed_account`): its frame runs the default code, so its EVM has
    no code, as for an account without code.
    """
    frame_context = tx_env.frame_context
    assert frame_context is not None

    if frame.value > U256(0) and not is_account_alive(
        tx_env.state, resolved_target
    ):
        charge_frame_state_gas(frame_context, StateGasCosts.NEW_ACCOUNT)

    if is_keyed_account(tx_env.state, resolved_target):
        # The frame runs the default code, which follows no indicator:
        # nothing is loaded from `DEFAULT_ACCOUNT`, so it is not accessed.
        code_address = resolved_target
        disable_precompiles = False
        code = Bytes(b"")
    else:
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


def is_keyed_account(tx_state: TransactionState, address: Address) -> bool:
    """
    Check whether `address` is a _keyed account_: its code is the
    ECDSA-disabled delegation indicator naming [`DEFAULT_ACCOUNT`][da].

    A frame other than a proof frame that targets a keyed account runs the
    protocol default code, as for an account without code, and the default
    code authenticates it against the key in its storage (see
    `account_key`).

    [da]: ref:ethereum.forks.bogota.transactions.frame_transaction.DEFAULT_ACCOUNT
    """  # noqa: E501
    code = get_code(tx_state, get_account(tx_state, address).code_hash)
    return code == ECDSA_DISABLED_DELEGATION_MARKER + DEFAULT_ACCOUNT


def runs_default_code(
    tx_state: TransactionState, resolved_target: Address
) -> bool:
    """
    Check whether a frame other than a proof frame runs the protocol
    default code at `resolved_target`: a target that is neither a protocol
    verifier nor a precompile, and that has no code or is a keyed account
    (see `is_keyed_account`).

    The target's account is read in every case, as the frame's access to
    its target reads it.
    """
    target_account = get_account(tx_state, resolved_target)
    if resolved_target in PROTOCOL_VERIFIERS:
        return False
    if resolved_target in PRE_COMPILED_CONTRACTS:
        return False
    if target_account.code_hash == EMPTY_CODE_HASH:
        return True
    return is_keyed_account(tx_state, resolved_target)


def execute_storage_instruction(evm: Evm, op: Ops) -> None:
    """
    Execute the storage instruction `op` for the default code, on the
    operands already on the stack, and trace it as the interpreter traces
    each instruction it executes.
    """
    evm_trace(evm, OpStart(op))
    try:
        op_implementation[op](evm)
    except ExceptionalHalt as error:
        evm_trace(evm, OpException(error))
        raise
    evm_trace(evm, OpEnd())


def read_key_word(evm: Evm, index: int) -> Bytes:
    """
    Read word `index` of the current account's key from its storage, as an
    `SLOAD` that the account executes reads it: charging the slot's warm or
    cold access to the frame and warming the slot.
    """
    push(evm.stack, KEY_SLOT + U256(index))
    execute_storage_instruction(evm, Ops.SLOAD)
    return pop(evm.stack).to_be_bytes32()


def write_key_word(evm: Evm, index: int, word: Bytes) -> None:
    """
    Write `word` as word `index` of the current account's key, as an
    `SSTORE` that the account executes writes it, with that instruction's
    checks, charges, refunds and journaling.
    """
    push(evm.stack, U256.from_be_bytes(word))
    push(evm.stack, KEY_SLOT + U256(index))
    execute_storage_instruction(evm, Ops.SSTORE)


def account_key(evm: Evm) -> Optional[Tuple[Address, Bytes]]:
    """
    Return the key the default code authenticates the current account
    with: a verifier, and the `key` of a claim under that verifier.

    A keyed account holds `verifier || k || key` in its storage, from
    [`KEY_SLOT`][ks] on, right-padded with zero bytes to whole words: two
    words for a short key, three for a long one (see `read_key_word`). A
    stored length outside the bounds of a claim's `key` gives no key, and
    the default code reverts. Any other account is authenticated by its
    secp256k1 signature: the verifier is the secp256k1 protocol verifier,
    and the key is the account's address, left-padded.

    [ks]: ref:ethereum.forks.bogota.transactions.frame_transaction.KEY_SLOT
    """  # noqa: E501
    account = evm.current_target
    if not is_keyed_account(evm.tx_env.state, account):
        return SECP256K1_VERIFIER_ADDRESS, address_key(account)

    stored = read_key_word(evm, 0) + read_key_word(evm, 1)
    verifier = Address(stored[: KEY_HEADER_LENGTH - 1])
    key_length = stored[KEY_HEADER_LENGTH - 1]
    if not MIN_CLAIM_FIELD_LENGTH <= key_length <= MAX_CLAIM_FIELD_LENGTH:
        return None
    if KEY_HEADER_LENGTH + key_length > len(stored):
        stored += read_key_word(evm, 2)
    key = stored[KEY_HEADER_LENGTH : KEY_HEADER_LENGTH + key_length]
    return verifier, Bytes(key)


def proves_key(
    tx_env: TransactionEnvironment, verifier: Address, key: Bytes
) -> bool:
    """
    Check whether the transaction proves `key` under `verifier`: some proof
    frame proves, under `verifier`, the claim of `key` over the signature
    hash of 32 or of 40 bytes, as `HASCLAIM` tests each (see
    `proves_claim`). The verifier decides which of the two lengths it
    accepts.
    """
    frame_context = tx_env.frame_context
    assert frame_context is not None

    signature_hash_40 = frame_context.signature_hash_40
    for msg_length in (Hash32.LENGTH, Hash40.LENGTH):
        claim = encode_claim(key, signature_hash_40[:msg_length])
        if proves_claim(
            frame_context.tx,
            signature_hash_40,
            verifier=Bytes32(address_key(verifier)),
            claim=claim,
        ):
            return True
    return False


def proves_account_key(evm: Evm) -> bool:
    """
    Check whether the transaction proves the key of the current account
    (see `account_key` and `proves_key`). Reading a keyed account's key
    charges the frame, and raises if the frame cannot cover it.
    """
    stored_key = account_key(evm)
    if stored_key is None:
        return False
    verifier, key = stored_key
    return proves_key(evm.tx_env, verifier, key)


def execute_default_verify_code(evm: Evm, frame: Frame) -> FrameStatus:
    """
    Execute the protocol default code of a `VERIFY` frame, returning the
    frame's status.

    The default code approves the scope allowed by the frame's flags,
    provided the frame carries no data and the transaction proves the
    key of the frame's resolved target (see `proves_account_key`).
    Anything else reverts the frame — which, for a `VERIFY` frame,
    invalidates the transaction.

    Besides reading a keyed account's key, the default code draws no
    execution gas of its own: the frame's only other execution charge is
    the resolved target's access, taken by `execute_frame` at frame
    entry. It can consume state gas through `APPROVE`, when incrementing
    the nonce creates the sender account. A charge that its pool cannot
    cover raises, halting the frame exceptionally.
    """
    allowed_scope = frame.flags & APPROVE_SCOPE_MASK
    # The frame is not allowed to approve anything.
    if not allowed_scope:
        return FrameStatus.FAILURE

    if len(frame.data) != 0:
        return FrameStatus.FAILURE

    if not proves_account_key(evm):
        return FrameStatus.FAILURE

    if not attempt_approval(evm.tx_env, allowed_scope):
        return FrameStatus.FAILURE

    return FrameStatus.SUCCESS


def delegate_to_default_code(evm: Evm) -> None:
    """
    Give the current account, which has no code, the ECDSA-disabled
    delegation indicator naming `DEFAULT_ACCOUNT`, making it a keyed
    account. The write is charged as the set-delegate operation charges its
    own first delegation.
    """
    frame_context = evm.tx_env.frame_context
    assert frame_context is not None
    tx_state = evm.tx_env.state
    account = evm.current_target

    if not is_account_alive(tx_state, account):
        charge_frame_state_gas(frame_context, StateGasCosts.NEW_ACCOUNT)
    charge_gas(evm, GasCosts.OPCODE_SETSELFDELEGATE_WRITE)
    charge_frame_state_gas(frame_context, StateGasCosts.AUTH_BASE)
    set_code(
        tx_state, account, ECDSA_DISABLED_DELEGATION_MARKER + DEFAULT_ACCOUNT
    )


def execute_default_set_key_code(evm: Evm, frame: Frame) -> FrameStatus:
    """
    Execute the set-key operation of the protocol default code, returning
    the frame's status: set the sender's key, and make the sender a keyed
    account if it is not one yet (see `is_keyed_account`).

    The frame's data is the selector, a verifier's 20-byte address and the
    new key, of a claim key's length. Malformed data, a transaction that
    does not prove the sender's current key (see `proves_account_key`), or
    one that does not prove the new key under the new verifier (see
    `proves_key`), reverts the frame.

    A sender without code first gets the indicator, written and charged as
    by `delegate_to_default_code`. The operation then stores
    `verifier || k || key`, right-padded to whole words, from
    [`KEY_SLOT`][ks] on, each word as an `SSTORE` that the sender executes
    (see `write_key_word`). A word that the new key does not use is neither
    read nor cleared. A charge that its pool cannot cover raises, halting
    the frame exceptionally.

    [ks]: ref:ethereum.forks.bogota.transactions.frame_transaction.KEY_SLOT
    """  # noqa: E501
    # The selector, the verifier, then the key.
    data = frame.data
    verifier_start = len(SET_KEY_SELECTOR)
    key_start = verifier_start + KEY_HEADER_LENGTH - 1
    key_length = len(data) - key_start
    if not MIN_CLAIM_FIELD_LENGTH <= key_length <= MAX_CLAIM_FIELD_LENGTH:
        return FrameStatus.FAILURE

    if not proves_account_key(evm):
        return FrameStatus.FAILURE

    verifier = Address(data[verifier_start:key_start])
    key = Bytes(data[key_start:])
    if not proves_key(evm.tx_env, verifier, key):
        return FrameStatus.FAILURE

    if not is_keyed_account(evm.tx_env.state, evm.current_target):
        delegate_to_default_code(evm)

    stored = verifier + bytes([key_length]) + key
    stored += bytes(-len(stored) % 32)
    for index in range(len(stored) // 32):
        write_key_word(evm, index, stored[index * 32 : (index + 1) * 32])
    return FrameStatus.SUCCESS


def execute_default_set_delegate_code(evm: Evm, frame: Frame) -> FrameStatus:
    """
    Execute the set-delegate operation of the protocol default code,
    returning the frame's status: give the sender, which has no code or is
    a keyed account, an ECDSA-disabled delegation ([EIP-7851]) to the
    address in the frame's data.

    Malformed data, a zero delegate, a delegate that is `DEFAULT_ACCOUNT`,
    which only the set-key operation writes, or a transaction that does
    not prove the sender's key (see `proves_account_key`), reverts the
    frame. Otherwise the operation writes the indicator for the sender at
    the write cost of `SETSELFDELEGATE`, and pays, as state gas, for the
    sender's account if it does not exist yet, and for the indicator if the
    sender had no code.

    [EIP-7851]: https://eips.ethereum.org/EIPS/eip-7851
    """
    frame_context = evm.tx_env.frame_context
    assert frame_context is not None
    tx_state = evm.tx_env.state
    sender = evm.current_target

    # The selector, then the address.
    data = frame.data
    if len(data) != SET_DELEGATE_DATA_LENGTH:
        return FrameStatus.FAILURE
    delegate_address = Address(data[len(SET_DELEGATE_SELECTOR) :])
    if delegate_address in (NULL_ADDRESS, DEFAULT_ACCOUNT):
        return FrameStatus.FAILURE

    if not proves_account_key(evm):
        return FrameStatus.FAILURE

    if not is_account_alive(tx_state, sender):
        charge_frame_state_gas(frame_context, StateGasCosts.NEW_ACCOUNT)

    charge_gas(evm, GasCosts.OPCODE_SETSELFDELEGATE_WRITE)
    if not is_keyed_account(tx_state, sender):
        charge_frame_state_gas(frame_context, StateGasCosts.AUTH_BASE)
    set_code(
        tx_state,
        sender,
        ECDSA_DISABLED_DELEGATION_MARKER + delegate_address,
    )
    return FrameStatus.SUCCESS


def execute_default_vouch_code(evm: Evm, frame: Frame) -> FrameStatus:
    """
    Execute the vouch operation of the protocol default code, returning
    the frame's status: set the sender's [EIP-8565] vouch storage at the
    key in the frame's data to the value after it, as the `VOUCH`
    instruction does. A zero value clears the vouch.

    Malformed data, or a transaction that does not prove the sender's key
    (see `proves_account_key`), reverts the frame. Otherwise the operation
    charges the gas of `VOUCH` and writes the vouch, which lasts for the
    rest of the transaction unless a later write clears it or the frame's
    state is rolled back.

    [EIP-8565]: https://eips.ethereum.org/EIPS/eip-8565
    """
    # The selector, the key, then the value.
    data = frame.data
    if len(data) != VOUCH_DATA_LENGTH:
        return FrameStatus.FAILURE

    if not proves_account_key(evm):
        return FrameStatus.FAILURE

    charge_gas(evm, GasCosts.OPCODE_VOUCH)
    key_start = len(VOUCH_SELECTOR)
    value_start = key_start + 32
    set_vouch_storage(
        evm.tx_env.state,
        evm.current_target,
        Bytes32(data[key_start:value_start]),
        U256.from_be_bytes(data[value_start:]),
    )
    return FrameStatus.SUCCESS


def execute_default_code(
    block_env: BlockEnvironment,
    tx_env: TransactionEnvironment,
    frame: Frame,
    journal: FrameJournal,
    operation: DefaultCodeOperation,
    resolved_target: Address,
    gas_meter: GasMeter,
    accessed_addresses: Set[Address],
    accessed_storage_keys: Set[Tuple[Address, Bytes32]],
    entry_snapshot: Optional[FrameContext],
) -> FrameOutcome:
    """
    Run `operation` of the protocol default code for a frame, and reduce
    its outcome.

    The default code is evaluated natively: it is not EVM code, and no
    account holds it. It runs on the frame's top-level EVM, which has no
    code (see `create_evm_from_frame`), so the storage reads and writes it
    makes are those of `SLOAD` and `SSTORE` executed by the frame's
    resolved target, charged to the frame's meter.

    A frame whose operation reverts or halts keeps none of its state
    changes or state gas, and a halted frame consumes its execution
    budget.
    On success the frame's accesses are committed back to the journal's
    warm sets, and its refunds are kept.
    """
    frame_context = tx_env.frame_context
    assert frame_context is not None
    state_budget = Uint(frame.gas_limits.state)
    execution_budget = Uint(frame.gas_limits.execution)
    state_snapshot = copy_tx_state(tx_env.state)

    halted = False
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
        status = operation(evm, frame)
    except ExceptionalHalt:
        halted = True
        status = FrameStatus.FAILURE

    refund_counter = 0
    if status == FrameStatus.SUCCESS:
        journal.warm_addresses.update(accessed_addresses)
        journal.warm_storage_keys.update(accessed_storage_keys)
        refund_counter = gas_meter.refund_counter
    else:
        restore_tx_state(tx_env.state, state_snapshot)
        restore_frame_context(tx_env, entry_snapshot)

    execution_used = execution_budget - Uint(gas_meter.gas_left)
    if halted:
        execution_used = execution_budget
    return FrameOutcome(
        receipt=FrameReceipt(
            status=status,
            gas_used=GasUsed(
                execution=execution_used,
                state=state_budget - Uint(frame_context.state_gas_left),
            ),
            logs=(),
        ),
        refund_counter=refund_counter,
        accounts_to_delete=set(),
    )


def verify_claim(
    block_env: BlockEnvironment,
    tx_env: TransactionEnvironment,
    frame: Frame,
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

    gas_meter = GasMeter(
        gas_left=ExecutionGas(Uint(frame.gas_limits.execution)),
        reservoir=None,
    )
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


def execute_frame(
    block_env: BlockEnvironment,
    tx_env: TransactionEnvironment,
    frame: Frame,
    journal: FrameJournal,
) -> FrameOutcome:
    """
    Run a single frame as a top-level call and reduce its outcome.

    Every frame is charged its resolved target's warm or cold access
    at frame entry, from its own execution gas budget, before
    anything else: resolving the target's code is how the protocol
    dispatches the frame. A `VERIFY` frame whose resolved target runs
    the protocol default code (see `runs_default_code`) then runs it
    instead of an EVM. A precompile target dispatches in every mode, and
    a protocol verifier target halts the frame exceptionally in every
    mode: only a proof frame, which `verify_claim` evaluates instead, may
    target one. As with an ordinary `CALL`, a caller that cannot cover
    the transferred value reverts the frame, consuming the gas charged
    so far. A `SENDER` frame at a sender that runs the default code, whose
    data starts with the selector of the set-delegate, the set-key or the
    vouch operation, then runs that operation. Any other frame at an
    account that runs the default code executes no code.

    The frame's receipt reports its usage of both gas dimensions at
    frame exit: the execution gas its meter consumed — the whole
    budget when the frame halted exceptionally — and its state budget
    less the remaining pool. A failing frame's state gas, the
    frame-entry charge included, rolls back to the checkpoint taken
    here at frame entry, so its receipt reports zero state gas.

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

    # Checkpoint at frame entry, before any charge: a failing frame's
    # state gas restores to here, and any edits it made to earlier
    # receipts are undone with it.
    entry_snapshot = copy_frame_context(tx_env)
    state_budget = Uint(frame.gas_limits.state)
    execution_budget = Uint(frame.gas_limits.execution)

    gas_meter = GasMeter(
        gas_left=ExecutionGas(execution_budget),
        reservoir=None,
    )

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
        # The target's access exceeded the frame's execution budget:
        # the frame halts exceptionally, consuming the budget whole.
        # Nothing else has been charged, so there is nothing to
        # restore.
        return FrameOutcome(
            receipt=FrameReceipt(
                status=FrameStatus.FAILURE,
                gas_used=GasUsed(execution=execution_budget, state=Uint(0)),
                logs=(),
            ),
            refund_counter=0,
            accounts_to_delete=set(),
        )

    target_runs_default_code = runs_default_code(tx_state, resolved_target)
    if frame.mode == FrameMode.VERIFY and target_runs_default_code:
        return execute_default_code(
            block_env,
            tx_env,
            frame,
            journal,
            execute_default_verify_code,
            resolved_target,
            gas_meter,
            accessed_addresses,
            accessed_storage_keys,
            entry_snapshot,
        )

    if frame.value != U256(0):
        caller_balance = get_account(tx_state, tx_env.origin).balance
        if caller_balance < frame.value:
            return FrameOutcome(
                receipt=FrameReceipt(
                    status=FrameStatus.FAILURE,
                    gas_used=GasUsed(
                        execution=execution_budget - Uint(gas_meter.gas_left),
                        state=Uint(0),
                    ),
                    logs=(),
                ),
                refund_counter=0,
                accounts_to_delete=set(),
            )

    if (
        frame.mode == FrameMode.SENDER
        and resolved_target == tx.sender
        and target_runs_default_code
    ):
        operation: Optional[DefaultCodeOperation] = None
        if frame.data[:1] == SET_DELEGATE_SELECTOR:
            operation = execute_default_set_delegate_code
        elif frame.data[:1] == SET_KEY_SELECTOR:
            operation = execute_default_set_key_code
        elif frame.data[:1] == VOUCH_SELECTOR:
            operation = execute_default_vouch_code
        if operation is not None:
            return execute_default_code(
                block_env,
                tx_env,
                frame,
                journal,
                operation,
                resolved_target,
                gas_meter,
                accessed_addresses,
                accessed_storage_keys,
                entry_snapshot,
            )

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
        # The frame's entry charges exceeded its own budgets: the
        # frame halts exceptionally, consuming its execution budget.
        restore_frame_context(tx_env, entry_snapshot)
        return FrameOutcome(
            receipt=FrameReceipt(
                status=FrameStatus.FAILURE,
                gas_used=GasUsed(
                    execution=execution_budget,
                    state=Uint(0),
                ),
                logs=(),
            ),
            refund_counter=0,
            accounts_to_delete=set(),
        )

    process_call(evm)

    if evm.error is not None:
        # The frame failed: `process_call` rolled its state gas back
        # to the call, and this restore extends the rollback over the
        # frame-entry charge.
        restore_frame_context(tx_env, entry_snapshot)

    gas_used = GasUsed(
        execution=execution_budget - Uint(gas_meter.gas_left),
        state=state_budget - Uint(frame_context.state_gas_left),
    )
    if evm.error is None:
        commit_pending_delegations(tx_env.state)
        journal.warm_addresses.update(evm.accessed_addresses)
        journal.warm_storage_keys.update(evm.accessed_storage_keys)
        receipt = FrameReceipt(
            status=FrameStatus.SUCCESS, gas_used=gas_used, logs=evm.logs
        )
        accounts_to_delete = set(evm.accounts_to_delete)
    else:
        receipt = FrameReceipt(
            status=FrameStatus.FAILURE, gas_used=gas_used, logs=()
        )
        accounts_to_delete = set()

    return FrameOutcome(
        receipt=receipt,
        refund_counter=gas_meter.refund_counter,
        accounts_to_delete=accounts_to_delete,
    )


def process_frames(
    block_env: BlockEnvironment,
    tx_env: TransactionEnvironment,
) -> TransactionOutput:
    """
    Execute the frames of a frame transaction in order.

    Each frame runs against fresh gas pools holding its declared
    budgets: a gas meter for the execution dimension and the frame
    context's state gas pool for the state dimension. Unused gas is
    not available to later frames. Between frames the transient
    storage is discarded and the environment's origin is rebound to
    the caller of the frame about to run. The vouch storage is kept.

    A failing frame of an atomic batch unrolls the batch, and the
    remaining batch frames are skipped.

    Both gas dimensions settle from the final receipts: each frame's
    unused gas is its budget less its receipt's usage, so gas a
    rollback or a later frame's refill removed from a receipt counts
    as unused without further accounting.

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

    open_batch: Optional[AtomicBatch] = None
    skip_batch = False

    for index, frame in enumerate(tx.frames):
        frame_context.current_frame_index = Uint(index)
        has_batch_flag = FrameFlag.ATOMIC_BATCH in frame.flags

        if has_batch_flag and open_batch is None:
            context_snapshot = copy_frame_context(tx_env)
            assert context_snapshot is not None
            open_batch = AtomicBatch(
                first_frame_index=Uint(index),
                state_snapshot=copy_tx_state(tx_state),
                context_snapshot=context_snapshot,
                journal=copy_frame_journal(journal),
            )

        if skip_batch:
            # A frame of a failed atomic batch never executes; its
            # zero-usage receipt makes its allotted gas — in both
            # dimensions — count as unused.
            frame_context.frame_receipts.append(
                FrameReceipt(
                    status=FrameStatus.SKIPPED,
                    gas_used=GasUsed(execution=Uint(0), state=Uint(0)),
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

        # Transient storage is discarded between frames. Vouch storage
        # lasts until the end of the transaction.
        tx_state.transient_storage.clear()

        # The ORIGIN opcode returns the frame's caller at every call
        # depth.
        if frame.mode == FrameMode.SENDER:
            tx_env.origin = tx.sender
        else:
            tx_env.origin = FRAME_ENTRY_POINT

        # Seed the frame's state gas pool from its declared budget.
        frame_context.state_gas_left = StateGas(Uint(frame.gas_limits.state))

        if frame.mode == FrameMode.PROOF:
            if not verify_claim(block_env, tx_env, frame):
                raise FrameTransactionExecutionError(
                    "proof frame claim does not hold"
                )
            # A proof frame is charged its full execution budget, so its
            # usage does not depend on the proof.
            frame_context.frame_receipts.append(
                FrameReceipt(
                    status=FrameStatus.SUCCESS,
                    gas_used=GasUsed(
                        execution=Uint(frame.gas_limits.execution),
                        state=Uint(0),
                    ),
                    logs=(),
                )
            )
            continue

        outcome = execute_frame(block_env, tx_env, frame, journal)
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
            journal = unroll_atomic_batch(tx_env, open_batch)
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

    # Settle both dimensions from the final receipts; every frame has
    # exactly one.
    unused_execution_gas = Uint(0)
    unused_state_gas = Uint(0)
    state_gas_used = Uint(0)
    for frame, receipt in zip(
        tx.frames, frame_context.frame_receipts, strict=True
    ):
        unused_execution_gas += (
            Uint(frame.gas_limits.execution) - receipt.gas_used.execution
        )
        unused_state_gas += (
            Uint(frame.gas_limits.state) - receipt.gas_used.state
        )
        state_gas_used += receipt.gas_used.state

    return TransactionOutput(
        gas_left=ExecutionGas(unused_execution_gas),
        refund_counter=U256(journal.refund_counter),
        logs=logs,
        accounts_to_delete=journal.accounts_to_delete,
        error=None,
        return_data=Bytes(b""),
        state_gas_left=StateGas(unused_state_gas),
        state_gas_used=int(state_gas_used),
    )
