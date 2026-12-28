"""
Test-side interactions with system contracts.

The interaction classes (`SystemContractInteractionTransaction` /
`SystemContractInteractionContract`) drive any mix of
`SystemContractRequest`s from a transaction or a relay contract.
"""

from dataclasses import dataclass, field, replace
from typing import List, Self, Sequence, Type

from execution_testing.base_types import Address, HashInt, Storage
from execution_testing.forks import (
    FeeSystemContractRequest,
    SystemContractRequest,
)
from execution_testing.vm import Bytecode, Op

from .account_types import EOA, Alloc
from .transaction_types import Transaction


def relay_contract_code(
    requests: Sequence[SystemContractRequest],
    *,
    call_type: Op,
    extra_code: Bytecode,
    gas_limits: List[int | None] | None = None,
) -> Bytecode:
    """
    Build the code of a relay contract that issues each request by calling its
    system contract with the request's calldata.

    The contract reads the concatenated request calldata from its own calldata,
    copies each request payload into memory and issues `call_type` to the
    corresponding system contract.

    `gas_limits` is an optional list, aligned with `requests`, that overrides
    the gas forwarded to each inner call. It is only used by the out-of-gas
    test functions; a `None` entry (or omitting the list) forwards all
    available gas via `Op.GAS`.
    """
    if gas_limits is not None:
        assert len(gas_limits) == len(requests), (
            "gas_limits must be aligned with requests"
        )
    code = Bytecode()
    current_offset = 0
    for i, r in enumerate(requests):
        gas_limit = gas_limits[i] if gas_limits is not None else None
        value_arg = [r.value] if call_type in (Op.CALL, Op.CALLCODE) else []
        code += Op.CALLDATACOPY(0, current_offset, len(r.calldata)) + Op.POP(
            call_type(
                Op.GAS if gas_limit is None else gas_limit,
                r.system_contract_address,
                *value_arg,
                0,
                len(r.calldata),
                0,
                0,
            )
        )
        current_offset += len(r.calldata)
    return code + extra_code


@dataclass(kw_only=True, frozen=True)
class SystemContractInteractionBase:
    """Base class for all types of request transactions we want to test."""

    sender_account: EOA | None = None
    """Account that sends the transaction."""
    requests: Sequence[SystemContractRequest]
    """Requests to be included in the block."""
    gas_limits: List[int | None] | None = None
    """
    Optional per-request gas overrides, aligned with `requests`. Only set by
    the out-of-gas test functions; left `None` for normal tests so the
    automatic transaction gas-limit (and full inner-call gas) applies.
    """

    @property
    def request_source_address(self) -> Address | None:
        """Address recorded as the source of the requests."""
        raise NotImplementedError

    def transactions(self) -> List[Transaction]:
        """Return the transactions that trigger the requests."""
        raise NotImplementedError

    def update_pre(self, pre: Alloc) -> Self:
        """
        Allocate accounts/contracts in `pre` and return a new instance with
        the allocated state populated. Does not mutate `self`, so the
        parametrize value remains pristine across fixture format runs.
        """
        raise NotImplementedError


@dataclass(kw_only=True, frozen=True)
class SystemContractInteractionTransaction(SystemContractInteractionBase):
    """
    Describe requests originated from an externally owned account, one
    transaction per request.
    """

    @property
    def request_source_address(self) -> Address | None:
        """The sender account is the source of the requests."""
        return self.sender_account

    def transactions(self) -> List[Transaction]:
        """Return one transaction per request."""
        assert self.sender_account is not None, (
            "Sender account not initialized"
        )
        txs: List[Transaction] = []
        for i, request in enumerate(self.requests):
            gas_limit = (
                self.gas_limits[i] if self.gas_limits is not None else None
            )
            txs.append(
                Transaction(
                    gas_limit=gas_limit,
                    to=request.system_contract_address,
                    value=request.value,
                    data=request.calldata,
                    sender=self.sender_account,
                )
            )
        return txs

    def update_pre(self, pre: Alloc) -> Self:
        """Return a copy of self with `sender_account` populated."""
        return replace(self, sender_account=pre.fund_eoa())


@dataclass(kw_only=True, frozen=True)
class SystemContractInteractionContract(SystemContractInteractionBase):
    """Describe requests originated from a relay contract."""

    tx_value: int = 0
    """Value to send with the transaction."""

    contract_balance: int | None = None
    """
    Balance of the relay contract that sends the requests. `None` (the
    default) funds the contract with the sum of the request values, which is
    always enough to forward each request's value.
    """
    contract_address: Address | None = None
    """Address of the relay contract that sends the requests."""
    entry_address: Address | None = None
    """Address to send the transaction to."""

    call_type: Op = field(default_factory=lambda: Op.CALL)
    """Type of call to be made to the system contract."""
    call_depth: int = 2
    """Frame depth of the system contract when it processes the requests."""
    extra_code: Bytecode = field(default_factory=Bytecode)
    """Extra code to be included in the relay contract."""

    @property
    def request_source_address(self) -> Address | None:
        """The relay contract is the source of the requests."""
        return self.contract_address

    @property
    def contract_code(self) -> Bytecode:
        """Code used by the relay contract."""
        return relay_contract_code(
            self.requests,
            call_type=self.call_type,
            extra_code=self.extra_code,
            gas_limits=self.gas_limits,
        )

    def transactions(self) -> List[Transaction]:
        """Return the single transaction that drives the relay contract."""
        assert self.entry_address is not None, "Entry address not initialized"
        return [
            Transaction(
                to=self.entry_address,
                value=self.tx_value,
                data=b"".join(r.calldata for r in self.requests),
                sender=self.sender_account,
            )
        ]

    @property
    def contract_storage(self) -> Storage | None:
        """Initial storage for the relay contract."""
        return None

    def update_pre(self, pre: Alloc) -> Self:
        """
        Return a copy of self with the allocated sender/contract/entry
        addresses populated.
        """
        sender_account = pre.fund_eoa()
        contract_balance = (
            self.contract_balance
            if self.contract_balance is not None
            else sum(r.value for r in self.requests)
        )
        contract_address = pre.deploy_contract(
            code=self.contract_code,
            balance=contract_balance,
            storage=self.contract_storage,
        )
        entry_address = contract_address
        if self.call_depth > 2:
            for _ in range(1, self.call_depth - 1):
                entry_address = pre.deploy_contract(
                    code=Op.CALLDATACOPY(0, 0, Op.CALLDATASIZE)
                    + Op.POP(
                        Op.CALL(
                            Op.GAS,
                            entry_address,
                            0,
                            0,
                            Op.CALLDATASIZE,
                            0,
                            0,
                        )
                    ),
                )
        return replace(
            self,
            sender_account=sender_account,
            contract_address=contract_address,
            entry_address=entry_address,
        )


@dataclass(kw_only=True, frozen=True)
class SystemContractInteractionMeasuredOutOfGasContract(
    SystemContractInteractionContract
):
    """
    Relay-contract interaction that self-measures each request's gas cost and
    forces the requests marked invalid (`valid=False`) out of gas by forwarding
    one gas less than required, independent of the fork's gas schedule.

    Reuses `SystemContractInteractionContract` for the driving transaction and
    pre-state allocation.
    """

    exact_gas_indices: Sequence[int] = ()
    """
    Indices of the requests forwarded exactly the gas requirement. They must
    be marked valid: the call succeeds with nothing to spare.
    """
    exact_gas_margin: int = 0
    """
    Gas the system contract needs on top of what it consumes, added to the
    measured requirement. Covers checks the contract makes against its
    remaining gas, such as the SSTORE sentry, that the measurement cannot
    see. The requests marked invalid are forwarded one gas less than the
    requirement plus this margin.
    """
    record_call_results: bool = False
    """
    Record each boundary call's `CALL` return value (`0` or `1`) in the relay
    contract's storage at its request index. Zero-expected slots start with a
    canary value so `post` distinguishes a failed call from an untouched slot,
    even when two boundary requests share identical calldata.
    """

    @property
    def expected_call_results(self) -> Storage:
        """Return the expected relay storage for recorded boundary calls."""
        if not self.record_call_results:
            return Storage()
        return Storage(
            {
                HashInt(i): HashInt(int(self.requests[i].valid))
                for i in range(len(self.requests))
                if not self.requests[i].valid or i in self.exact_gas_indices
            }
        )

    @property
    def contract_storage(self) -> Storage | None:
        """Pre-populate canary values for zero-expected call result slots."""
        if not self.record_call_results:
            return None
        return self.expected_call_results.canary()

    @property
    def contract_code(self) -> Bytecode:
        """
        Build a relay contract that measures, at runtime, the gas each system
        contract request needs, then forces the requests marked invalid out of
        gas by forwarding one gas less than required.

        Like `relay_contract_code`, the contract reads the concatenated request
        calldata from its own calldata. It then issues, in order:

        1. A warm-up call for the first valid request, warming the predeploy
           account and its storage slots so the measurement reflects the warm
           cost.
        2. A measured call for the second valid request, capturing `GAS` around
           the call to record its total cost (CALL base cost + value transfer
           + the gas value stipend + the callee's own consumption).
        3. Full-gas calls for any remaining valid requests.
        4. An overhead probe: a call identical to (2) that forwards only
           minimal gas so the callee runs out, isolating everything except the
           callee's own consumption. Subtracting it from (2) yields the gas
           that must be forwarded for the callee to succeed.
        5. A call for each invalid request forwarding `(total - overhead) +
           exact_gas_margin - 1` gas, one short of the requirement, so it runs
           out of gas and is not enqueued.
        6. A call for each request in `exact_gas_indices` forwarding exactly
           `(total - overhead) + exact_gas_margin` gas, so it succeeds with
           nothing to spare.

        Because steps (2) and (4) use byte-identical op sequences (including a
        same-width gas `PUSH`), every base-opcode cost cancels in the
        subtraction, making the forced out-of-gas independent of the fork's
        gas schedule.

        All requests must share the same calldata length and either all carry
        value or all carry zero value so the measured CALL overhead (and value
        stipend, if any) applies uniformly to each call, and the requests
        issued in steps (5) and (6) must take the same execution path in the
        system contract as the measured request in step (2).
        """
        exact_indices = list(self.exact_gas_indices)
        assert exact_indices == sorted(set(exact_indices)), (
            "exact_gas_indices must be strictly increasing"
        )
        assert all(self.requests[i].valid for i in exact_indices), (
            "exact-gas requests must be marked valid"
        )
        valid_indices = [
            i
            for i, r in enumerate(self.requests)
            if r.valid and i not in exact_indices
        ]
        invalid_indices = [
            i for i, r in enumerate(self.requests) if not r.valid
        ]
        assert len(valid_indices) >= 2, (
            "measured_out_of_gas_relay_code needs at least two valid requests "
            "outside exact_gas_indices"
        )
        assert invalid_indices, (
            "measured_out_of_gas_relay_code needs at least one invalid request"
        )
        # Exact-gas calls are issued last, so they must also be the last
        # requests for the enqueue order to match the request order.
        assert all(i > max(valid_indices) for i in exact_indices), (
            "exact_gas_indices must come after every other valid request"
        )
        assert len({len(r.calldata) for r in self.requests}) == 1, (
            "all requests must share the same calldata length"
        )
        assert len({r.value > 0 for r in self.requests}) == 1, (
            "all requests must uniformly carry either non-zero or zero value"
        )

        offsets: List[int] = []
        current = 0
        for r in self.requests:
            offsets.append(current)
            current += len(r.calldata)

        # Scratch memory for the measurement, above the calldata that every
        # call copies to memory 0, so the copies never overwrite it. It stays
        # at 0x400 for requests that fit below it.
        longest_calldata = max(len(r.calldata) for r in self.requests)
        calldata_end = (longest_calldata + 31) // 32 * 32
        measure_total_slot = max(0x400, calldata_end)
        measure_overhead_slot = measure_total_slot + 32

        def issue(
            *,
            index: int,
            gas_argument: Bytecode | Op,
            measure_into: int | None = None,
            result_slot: int | None = None,
        ) -> Bytecode:
            r = self.requests[index]
            copy = Op.CALLDATACOPY(0, offsets[index], len(r.calldata))
            call = Op.CALL(
                gas_argument,
                r.system_contract_address,
                r.value,
                0,
                len(r.calldata),
                0,
                0,
            )
            if measure_into is not None:
                return (
                    copy
                    + Op.GAS
                    + call
                    + Op.POP
                    + Op.GAS
                    + Op.SWAP1
                    + Op.SUB
                    + Op.PUSH2(measure_into)
                    + Op.MSTORE
                )
            if result_slot is not None:
                return copy + Op.SSTORE(result_slot, call)
            return copy + Op.POP(call)

        warmup_index = valid_indices[0]
        probe_index = valid_indices[1]

        code = issue(index=warmup_index, gas_argument=Op.GAS)
        code += issue(
            index=probe_index,
            # Forward all gas using the same PUSH opcode in both calls:
            # Op.GAS and Op.PUSH0 could diverge in gas cost in the future.
            gas_argument=Op.PUSH4[0xFFFFFFFF],
            measure_into=measure_total_slot,
        )
        for i in valid_indices[2:]:
            code += issue(index=i, gas_argument=Op.GAS)
        # The overhead probe reuses the second valid request so its call value
        # and calldata size (hence CALL base cost) match the total measurement
        # exactly.
        code += issue(
            index=probe_index,
            gas_argument=Op.PUSH4[0],
            measure_into=measure_overhead_slot,
        )
        required_gas = Op.SUB(
            Op.MLOAD(measure_total_slot), Op.MLOAD(measure_overhead_slot)
        )
        if self.exact_gas_margin:
            required_gas = Op.ADD(required_gas, self.exact_gas_margin)
        for i in invalid_indices:
            code += issue(
                index=i,
                gas_argument=Op.SUB(required_gas, 1),
                result_slot=i if self.record_call_results else None,
            )
        for i in exact_indices:
            code += issue(
                index=i,
                gas_argument=required_gas,
                result_slot=i if self.record_call_results else None,
            )
        return code + self.extra_code


def fee_increment_blocks(
    request_class: Type[FeeSystemContractRequest], n: int
) -> List[List[SystemContractInteractionContract]]:
    """
    Return N blocks such that each subsequent block has an increasing fee for
    the requests of `request_class`.

    Each block contains the number of requests required to reach the next fee
    increment (plus the per-block target), built from sequential indices via
    `from_index` and wrapped in a relay-contract interaction.
    """
    blocks = []
    previous_excess = 0
    request_index = 0
    previous_fee = 0
    for required_excess_requests in request_class.get_n_fee_increments(n):
        requests_required = (
            required_excess_requests
            + request_class.target_per_block
            - previous_excess
        )
        fee = request_class.get_fee(previous_excess)
        assert fee > previous_fee
        blocks.append(
            [
                SystemContractInteractionContract(
                    requests=[
                        request_class.from_index(i)
                        for i in range(
                            request_index,
                            request_index + requests_required,
                        )
                    ],
                )
            ]
        )
        previous_fee = fee
        request_index += requests_required
        previous_excess = required_excess_requests

    return blocks
