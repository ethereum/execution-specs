"""
Ethereum Virtual Machine (EVM) Interpreter.

.. contents:: Table of Contents
    :backlinks: none
    :local:

Introduction
------------

A straightforward interpreter that executes EVM code.
"""

from dataclasses import dataclass
from typing import Optional, Set, Tuple, final

from ethereum_types.bytes import Bytes
from ethereum_types.numeric import U256, Uint, ulen

from ethereum.exceptions import EthereumException
from ethereum.state import EMPTY_ACCOUNT, Address
from ethereum.trace import (
    EvmStop,
    OpEnd,
    OpException,
    OpStart,
    PrecompileEnd,
    PrecompileStart,
    TransactionEnd,
    evm_trace,
)
from ethereum.utils.numeric import ceil32

from ..blocks import Log
from ..fork_types import ExecutionGas, StateGas
from ..state_tracker import (
    TransactionState,
    account_deployable,
    copy_tx_state,
    destroy_storage,
    get_account,
    get_code,
    get_pre_state_account,
    increment_nonce,
    is_account_alive,
    is_tcreate_account,
    mark_account_created,
    move_ether,
    restore_tx_state,
    set_code,
)
from ..vm.gas import (
    GasCosts,
    GasMeter,
    StateGasCosts,
    StateGasReservoir,
    charge_gas,
    charge_state_gas,
    charge_state_gas_from_meter,
    commit_state_gas,
    credit_frame_state_gas_refund,
    forfeit_remaining_gas,
    refund_state_gas,
    restore_state_gas,
    restore_state_gas_to_entry,
    tx_state_gas_used,
)
from ..vm.precompiled_contracts.mapping import PRE_COMPILED_CONTRACTS
from ..vm.protocol_verifiers.mapping import PROTOCOL_VERIFIERS
from . import (
    BlockEnvironment,
    Evm,
    TopLevelContext,
    TransactionEnvironment,
    copy_frame_context,
    emit_transfer_log,
    is_pure_context,
    restore_frame_context,
)
from .eoa_delegation import resolve_delegated_code_address, set_delegation
from .exceptions import (
    AddressCollision,
    CallToProtocolVerifier,
    ExceptionalHalt,
    InvalidContractPrefix,
    InvalidInPureContext,
    InvalidOpcode,
    OutOfGasError,
    Revert,
    StackDepthLimitError,
)
from .instructions import PURE_CONTEXT_ADMITTED_OPS, Ops, op_implementation
from .runtime import get_valid_jump_destinations

STACK_DEPTH_LIMIT = Uint(1024)
MAX_CODE_SIZE = 0x10000
MAX_INIT_CODE_SIZE = 2 * MAX_CODE_SIZE


@final
@dataclass
class TransactionOutput:
    """
    Settled output of a transaction's execution.

    Carry the figures fee settlement and the receipt need, so the EVM
    frames themselves never leave the interpreter. Produced by
    [`process_top_level`][ptl] for a transaction's single top-level
    call, and by [`process_frames`][pf] for a frame transaction's
    frame sequence.

    [ptl]: ref:ethereum.forks.bogota.vm.interpreter.process_top_level
    [pf]: ref:ethereum.forks.bogota.vm.frame_interpreter.process_frames
    """

    gas_left: ExecutionGas
    """Execution gas remaining after execution."""

    refund_counter: U256
    """Gas eligible for refund at the end of the transaction."""

    logs: Tuple[Log, ...]
    """Logs emitted during execution; empty when it failed."""

    error: Optional[EthereumException]
    """The error the execution halted with, if any."""

    return_data: Bytes
    """The output of the execution."""

    state_gas_left: StateGas
    """
    State gas not charged at settlement: the reservoir remainder for a
    regular transaction, or the frames' unused state budgets — skipped
    frames and refill-reduced receipts included — for a frame
    transaction.
    """

    state_gas_used: int
    """Net state gas consumed; negative when refunds exceed charges."""


def charge_value_transfer_to_non_alive_account(
    state: TransactionState,
    gas_meter: GasMeter,
    recipient: Address,
    value: U256,
) -> None:
    """
    Charge the state gas for creating `recipient` when a value
    transfer revives an account that is not alive.
    """
    if value > U256(0) and not is_account_alive(state, recipient):
        charge_state_gas_from_meter(gas_meter, StateGasCosts.NEW_ACCOUNT)


def create_evm(
    block_env: BlockEnvironment,
    tx_env: TransactionEnvironment,
    top_level_context: TopLevelContext,
    gas_meter: GasMeter,
) -> Evm:
    """
    Build the transaction's top-level frame.

    Apply the EIP-7702 authorizations, charge the state-dependent
    dispatch costs to `gas_meter`, and resolve the code the frame
    runs. A preparation failure -- a creation-address collision or
    insufficient gas -- raises instead of building a frame, leaving
    the caller to roll back the state and gas the preparation charged
    and settle the transaction without dispatching.
    """
    current_target = top_level_context.recipient
    if top_level_context.is_create:
        call_data = Bytes(b"")
    else:
        call_data = top_level_context.data

    code_address: Optional[Address] = None
    disable_precompiles = False
    accessed_addresses: Set[Address] = set()
    accessed_storage_keys = set(tx_env.access_list_storage_keys)

    ## Apply the 7702 delegations
    if tx_env.authorizations != ():
        accessed_authorities = set_delegation(block_env, tx_env, gas_meter)
        accessed_addresses.update(accessed_authorities)
        commit_state_gas(gas_meter)

    ## Warm up the access sets
    accessed_addresses.add(block_env.coinbase)
    accessed_addresses.update(PRE_COMPILED_CONTRACTS.keys())
    accessed_addresses.add(tx_env.origin)
    accessed_addresses.update(tx_env.access_list_addresses)
    accessed_addresses.add(current_target)

    ## Resolve dispatch and charge its state-dependent costs
    if top_level_context.is_create:
        if not account_deployable(tx_env.state, current_target):
            raise AddressCollision()

        if (
            get_pre_state_account(tx_env.state, current_target)
            == EMPTY_ACCOUNT
        ):
            charge_state_gas_from_meter(gas_meter, StateGasCosts.NEW_ACCOUNT)

        code = top_level_context.data
    else:
        charge_value_transfer_to_non_alive_account(
            tx_env.state, gas_meter, current_target, top_level_context.value
        )

        code_address, disable_precompiles = resolve_delegated_code_address(
            tx_env.state,
            gas_meter,
            accessed_addresses,
            top_level_context.recipient,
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
        current_target=current_target,
        value=top_level_context.value,
        call_data=call_data,
        should_transfer_value=True,
        is_static=False,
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
        accessed_addresses=accessed_addresses,
        accessed_storage_keys=accessed_storage_keys,
        # Outcome
        running=True,
        output=b"",
        error=None,
    )


def process_top_level(
    block_env: BlockEnvironment,
    tx_env: TransactionEnvironment,
) -> TransactionOutput:
    """
    Execute the top level of a transaction.

    Prepare the transaction's top-level EVM frame and dispatch it: a
    contract creation or a call, per the transaction environment. A
    preparation failure rolls back everything the preparation changed
    and never dispatches; the transaction then settles as if
    execution halted at entry, forfeiting its entire gas grant.

    Parameters
    ----------
    block_env :
        Environment for the Ethereum Virtual Machine.
    tx_env :
        Environment for the transaction.

    Returns
    -------
    tx_output : `TransactionOutput`
        The settled output of the top-level execution.

    """
    top_level_context = tx_env.top_level_context
    assert top_level_context is not None
    assert tx_env.frame_context is None

    reservoir = StateGasReservoir(
        state_gas_left=tx_env.state_gas_reservoir,
        state_gas_baseline=tx_env.state_gas_reservoir,
    )
    gas_meter = GasMeter(
        gas_left=tx_env.execution_gas_grant,
        reservoir=reservoir,
    )

    prep_snapshot = copy_tx_state(tx_env.state)
    try:
        evm = create_evm(block_env, tx_env, top_level_context, gas_meter)
    except ExceptionalHalt as halt:
        # The rollback also reverts any applied delegations, so their
        # state gas commit is undone with it: roll state gas back to
        # frame entry, refilling every state charge.
        restore_tx_state(tx_env.state, prep_snapshot)
        restore_state_gas_to_entry(gas_meter, tx_env.state_gas_reservoir)
        forfeit_remaining_gas(gas_meter)
        return TransactionOutput(
            gas_left=gas_meter.gas_left,
            refund_counter=U256(gas_meter.refund_counter),
            logs=(),
            error=halt,
            return_data=Bytes(b""),
            state_gas_left=reservoir.state_gas_left,
            state_gas_used=tx_state_gas_used(
                gas_meter, tx_env.state_gas_reservoir
            ),
        )

    if top_level_context.is_create:
        process_create(evm)
    else:
        process_call(evm)

    # A failed execution contributes no logs.
    if evm.error:
        logs: Tuple[Log, ...] = ()
    else:
        logs = evm.logs

    tx_end = TransactionEnd(
        int(tx_env.execution_gas_grant) - int(gas_meter.gas_left),
        evm.output,
        evm.error,
    )
    evm_trace(evm, tx_end)

    return TransactionOutput(
        gas_left=gas_meter.gas_left,
        refund_counter=U256(gas_meter.refund_counter),
        logs=logs,
        error=evm.error,
        return_data=evm.output,
        state_gas_left=reservoir.state_gas_left,
        state_gas_used=tx_state_gas_used(
            gas_meter, tx_env.state_gas_reservoir
        ),
    )


def record_tcreate_balance_charge_owner(evm: Evm, address: Address) -> None:
    """
    Remember which frame paid a NEW_ACCOUNT charge for ``address``.

    Frame-transaction TCREATE refills credit this owner, not the frame
    that later drains the balance.
    """
    frame_context = evm.tx_env.frame_context
    if frame_context is not None:
        evm.tx_env.state.tcreate_balance_charge_owners[address] = (
            frame_context.current_frame_index
        )


def forget_tcreate_balance_charge_owner(evm: Evm, address: Address) -> None:
    """Drop a recorded TCREATE balance-charge owner after a refill."""
    evm.tx_env.state.tcreate_balance_charge_owners.pop(address, None)


def refund_tcreate_new_account_gas(evm: Evm, address: Address) -> None:
    """
    Refill the NEW_ACCOUNT state gas of a TCREATE account.

    Regular transactions credit the meter reservoir. Frame transactions
    credit the frame that paid the charge.
    """
    amount = StateGasCosts.NEW_ACCOUNT
    frame_context = evm.tx_env.frame_context
    if frame_context is None:
        refund_state_gas(evm, amount)
        return
    owner = evm.tx_env.state.tcreate_balance_charge_owners.get(
        address, frame_context.current_frame_index
    )
    credit_frame_state_gas_refund(frame_context, owner, amount)
    forget_tcreate_balance_charge_owner(evm, address)


def apply_tcreate_balance_gas(
    evm: Evm, address: Address, new_balance: U256
) -> None:
    """
    Apply the EIP-8360 balance state-gas table to one TCREATE account.

    Rows are evaluated in order. An unchanged balance is not a transfer
    and causes no adjustment.
    """
    tx_state = evm.tx_env.state
    if not is_tcreate_account(tx_state, address):
        return
    original = get_pre_state_account(tx_state, address).balance
    current = get_account(tx_state, address).balance
    if current == new_balance:
        return
    if original == U256(0) and current != U256(0) and new_balance == U256(0):
        refund_tcreate_new_account_gas(evm, address)
    elif original == U256(0) and current == U256(0) and new_balance != U256(0):
        charge_state_gas(evm, StateGasCosts.NEW_ACCOUNT)
        record_tcreate_balance_charge_owner(evm, address)


def process_create(evm: Evm) -> Evm:
    """
    Executes a call to create a smart contract.

    Parameters
    ----------
    evm :
        Currently running evm.

    Returns
    -------
    evm: :py:class:`~ethereum.forks.bogota.vm.Evm`
        Items containing execution specific objects.

    """
    tx_state = evm.tx_env.state
    # take snapshot of state before processing the message
    snapshot = copy_tx_state(tx_state)
    frame_context_snapshot = copy_frame_context(evm.tx_env)

    # EIP-8360: mark TCREATE membership after the snapshot so a failed
    # create (or a later revert of a parent frame) drops it on restore.
    is_tcreate = evm.current_target in tx_state.tcreate_initiating
    if is_tcreate:
        tx_state.tcreate_initiating.discard(evm.current_target)
        tx_state.tcreate_accounts.add(evm.current_target)

    # If the address where the account is being created has storage, it is
    # destroyed. This can only happen in the following highly unlikely
    # circumstances:
    # * The address created by a `CREATE` call collides with a subsequent
    #   `CREATE` or `CREATE2` call.
    # * The first `CREATE` happened before Spurious Dragon and left empty
    #   code.
    destroy_storage(tx_state, evm.current_target)

    # In the previously mentioned edge case the preexisting storage is ignored
    # for gas refund purposes. In order to do this we must track created
    # accounts.
    mark_account_created(tx_state, evm.current_target)

    increment_nonce(tx_state, evm.current_target)

    evm = process_call(evm)
    if not evm.error:
        contract_code = evm.output
        try:
            if len(contract_code) > 0:
                if contract_code[0] == 0xEF:
                    raise InvalidContractPrefix
            if len(contract_code) > MAX_CODE_SIZE:
                raise OutOfGasError
            # Hash cost for computing keccak256 of deployed bytecode
            code_hash_gas = ExecutionGas(
                GasCosts.OPCODE_KECCAK256_PER_WORD
                * ceil32(ulen(contract_code))
                // Uint(32)
            )
            charge_gas(evm, code_hash_gas)
            # EIP-8360: TCREATE waives per-byte code-deposit state gas; the
            # hash cost above is still charged.
            if not is_tcreate:
                code_deposit_state_gas = (
                    ulen(contract_code) * StateGasCosts.COST_PER_STATE_BYTE
                )
                charge_state_gas(evm, code_deposit_state_gas)
        except ExceptionalHalt as error:
            restore_tx_state(tx_state, snapshot)
            restore_frame_context(evm.tx_env, frame_context_snapshot)
            # A create frame never applies authorizations, so its
            # baseline is still the frame's entry reservoir.
            restore_state_gas(evm.gas_meter)
            forfeit_remaining_gas(evm.gas_meter)
            evm.output = b""
            evm.error = error
        else:
            set_code(tx_state, evm.current_target, contract_code)
    else:
        restore_tx_state(tx_state, snapshot)
        restore_frame_context(evm.tx_env, frame_context_snapshot)
    return evm


def process_call(evm: Evm) -> Evm:
    """
    Move ether and execute the relevant code.

    Parameters
    ----------
    evm :
        The EVM frame to execute.

    Returns
    -------
    evm: :py:class:`~ethereum.forks.bogota.vm.Evm`
        Items containing execution specific objects

    """
    tx_state = evm.tx_env.state
    if evm.depth > STACK_DEPTH_LIMIT:
        raise StackDepthLimitError("Stack depth limit reached")

    snapshot = copy_tx_state(tx_state)
    frame_context_snapshot = copy_frame_context(evm.tx_env)

    # Execute message code and handle errors
    try:
        if evm.should_transfer_value and evm.value != 0:
            # EIP-8360: state-gas for balance changes on TCREATE accounts.
            # A self-CALL or CALLCODE leaves both balances unchanged.
            if evm.caller != evm.current_target:
                apply_tcreate_balance_gas(
                    evm,
                    evm.current_target,
                    get_account(tx_state, evm.current_target).balance
                    + evm.value,
                )
                apply_tcreate_balance_gas(
                    evm,
                    evm.caller,
                    get_account(tx_state, evm.caller).balance - evm.value,
                )
            move_ether(
                tx_state,
                evm.caller,
                evm.current_target,
                evm.value,
            )
            if evm.caller != evm.current_target:
                emit_transfer_log(
                    evm,
                    evm.caller,
                    evm.current_target,
                    evm.value,
                )
        if evm.code_address in PROTOCOL_VERIFIERS:
            # A protocol verifier is claim-only: a proof frame evaluates
            # it without a message call, so every message call to it
            # halts. A call to an account that delegates to one is not a
            # call to it, and executes nothing, as for a precompile.
            if not evm.disable_precompiles:
                raise CallToProtocolVerifier(evm.code_address)
        elif evm.code_address in PRE_COMPILED_CONTRACTS:
            if not evm.disable_precompiles:
                evm_trace(evm, PrecompileStart(evm.code_address))
                PRE_COMPILED_CONTRACTS[evm.code_address](evm)
                evm_trace(evm, PrecompileEnd())
        else:
            while evm.running and evm.pc < ulen(evm.code):
                try:
                    op = Ops(evm.code[evm.pc])
                except ValueError as e:
                    raise InvalidOpcode(evm.code[evm.pc]) from e

                evm_trace(evm, OpStart(op))
                if op not in PURE_CONTEXT_ADMITTED_OPS and is_pure_context(
                    evm.tx_env
                ):
                    raise InvalidInPureContext(op)
                op_implementation[op](evm)
                evm_trace(evm, OpEnd())

            evm_trace(evm, EvmStop(Ops.STOP))

    except ExceptionalHalt as error:
        evm_trace(evm, OpException(error))
        # Frame settlement: refill state gas to the baseline, then
        # forfeit -- a halted frame returns no execution gas to its
        # parent. After these handlers the meter states exactly what
        # the frame gives back, so parents absorb unconditionally.
        restore_state_gas(evm.gas_meter)
        forfeit_remaining_gas(evm.gas_meter)
        evm.output = b""
        evm.error = error
    except Revert as error:
        evm_trace(evm, OpException(error))
        # Frame settlement: refill state gas to the baseline -- a
        # reverted frame returns its unspent `gas_left` to its parent.
        restore_state_gas(evm.gas_meter)
        evm.error = error

    if evm.error:
        restore_tx_state(tx_state, snapshot)
        restore_frame_context(evm.tx_env, frame_context_snapshot)
    return evm
