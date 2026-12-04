"""Code generating classes and functions."""

from dataclasses import dataclass
from enum import Enum, StrEnum, auto
from typing import Any, Dict, Generator, List, Self, SupportsBytes, Tuple, Type

from pydantic import Field

from execution_testing.base_types import Address, Bytes, Hash
from execution_testing.forks import Fork
from execution_testing.test_types import EOA, Transaction, ceiling_division
from execution_testing.vm import Bytecode, ForkOpcodeInterface, Op


class Initcode(Bytecode):
    """
    Helper class used to generate initcode for the specified deployment code.

    The execution gas cost of the initcode is calculated, and also the
    deployment gas costs for the deployed code.

    The initcode can be padded to a certain length if necessary, which does not
    affect the deployed code.

    Other costs such as the CREATE2 hashing costs or the initcode_word_cost of
    EIP-3860 are *not* taken into account by any of these calculated costs.
    """

    deploy_code: Bytes | Bytecode
    """
    Bytecode to be deployed by the initcode.
    """

    def __new__(
        cls,
        *,
        deploy_code: Bytecode | SupportsBytes | None = None,
        initcode_length: int | None = None,
        initcode_prefix: Bytecode | None = None,
        padding_byte: int = 0x00,
        name: str = "",
    ) -> Self:
        """
        Generate an initcode that returns a contract with the specified code.
        The initcode can be padded to a specified length for testing purposes.
        """
        if deploy_code is None:
            deploy_code = Bytecode()
        elif not isinstance(deploy_code, Bytecode):
            deploy_code = Bytes(deploy_code)
        if initcode_prefix is None:
            initcode_prefix = Bytecode()

        initcode = initcode_prefix
        code_length = len(deploy_code)

        # PUSHN: length=<bytecode length>. PUSH2 by default, widening to a
        # larger PUSH only when the deploy code exceeds 64KiB - 1 bytes.
        push_length_size = max(2, (code_length.bit_length() + 7) // 8)
        push_length = getattr(Op, f"PUSH{push_length_size}")
        initcode += push_length(code_length)

        # PUSH1: offset=0
        initcode += Op.PUSH1(0)

        # DUP2
        initcode += Op.DUP2

        # DUP3, CODECOPY and RETURN follow the offset push.
        tail = (
            Op.DUP3
            + Op.CODECOPY(data_size=code_length, new_memory_size=code_length)
            + Op.RETURN(code_deposit_size=len(deploy_code))
        )

        # PUSHN: deploy code offset = bytes so far + this PUSH (1 opcode byte
        # + its data) + tail, using the smallest PUSH that holds it. PUSH3 is
        # enough since initcode is capped at 131,072 bytes (Amsterdam), far
        # below 2**24; a larger offset makes PUSH3 raise.
        for push_offset_size in range(1, 4):
            deploy_code_offset = (
                len(initcode) + 1 + push_offset_size + len(tail)
            )
            if deploy_code_offset < 1 << (8 * push_offset_size):
                break
        push_offset = getattr(Op, f"PUSH{push_offset_size}")
        initcode += push_offset(deploy_code_offset) + tail

        initcode_plus_deploy_code = bytes(initcode) + bytes(deploy_code)
        padding_bytes = bytes()

        if initcode_length is not None:
            assert initcode_length >= len(initcode_plus_deploy_code), (
                "specified invalid length for initcode"
            )

            padding_bytes = bytes(
                [padding_byte]
                * (initcode_length - len(initcode_plus_deploy_code))
            )

        initcode_bytes = initcode_plus_deploy_code + padding_bytes
        instance = super().__new__(
            cls,
            initcode_bytes,
            popped_stack_items=initcode.popped_stack_items,
            pushed_stack_items=initcode.pushed_stack_items,
            max_stack_height=initcode.max_stack_height,
            min_stack_height=initcode.min_stack_height,
            name=name,
            opcode_list=initcode.opcode_list,
        )
        instance.deploy_code = deploy_code

        return instance

    def evm_gas(self, fork: Type[ForkOpcodeInterface]) -> int:
        """
        Gas cost of executing the initcode, charged before the code
        deposit fee.
        """
        return self.gas_cost(fork) - self.deployment_gas(fork)

    def deployment_gas(self, fork: Type[ForkOpcodeInterface]) -> int:
        """
        Gas cost of deploying the contract.
        """
        return Op.RETURN(code_deposit_size=len(self.deploy_code)).gas_cost(
            fork
        )


class CodeGasMeasure(Bytecode):
    """
    Helper class used to generate bytecode that measures gas usage of a
    bytecode, taking into account and subtracting any extra overhead gas costs
    required to execute. By default, the result gas calculation is saved to
    storage key 0.
    """

    code: Bytecode
    """
    Bytecode to be executed to measure the gas usage.
    """
    overhead_cost: int
    """
    Extra gas cost to be subtracted from extra operations.
    """
    extra_stack_items: int
    """
    Extra stack items that remain at the end of the execution.
    To be considered when subtracting the value of the previous GAS operation,
    and to be popped at the end of the execution.
    """
    sstore_key: int | Bytes
    """
    Storage key to save the gas used.
    """

    def __new__(
        cls,
        *,
        code: Bytecode,
        overhead_cost: int = 0,
        extra_stack_items: int = 0,
        sstore_key: int | Bytes = 0,
    ) -> Self:
        """Assemble the bytecode that measures gas usage."""
        res = Op.GAS + code + Op.GAS
        # We need to swap and pop for each extra stack item that remained from
        # the execution of the code
        res += (Op.SWAP1 + Op.POP) * extra_stack_items
        res += (
            Op.SWAP1
            + Op.SUB
            + Op.PUSH1[overhead_cost]
            + Op.GAS
            + Op.GAS
            + Op.SWAP1
            + Op.SUB
            + Op.ADD
            + Op.SWAP1
            + Op.SSTORE(sstore_key, Op.SUB)
        )

        instance = super().__new__(cls, res)
        instance.code = code
        instance.overhead_cost = overhead_cost
        instance.extra_stack_items = extra_stack_items
        instance.sstore_key = sstore_key
        return instance


class Conditional(Bytecode):
    """Helper class used to generate conditional bytecode."""

    _true_path_: Bytecode
    """Code the conditional runs when the condition holds."""

    _false_path_: Bytecode
    """Code the conditional runs when the condition does not hold."""

    def __new__(
        cls,
        *,
        condition: Bytecode | Op,
        if_true: Bytecode | Op | None = None,
        if_false: Bytecode | Op | None = None,
    ) -> Self:
        """
        Assemble the conditional bytecode.

        The branches are laid out one after the other, and two jumps pick
        which one runs:

            condition_jump   condition
                             JUMPI ----------+  taken if the condition holds
            false_branch     if_false        |
                             JUMP -------+   |  always taken
            true_branch      JUMPDEST <--|---+
                             if_true     |
            join             JUMPDEST <--+

        A run therefore executes one of two paths, which `branch()`
        returns:

            condition holds:  condition JUMPI  JUMPDEST if_true  [JUMPDEST]
            condition fails:  condition JUMPI  if_false  [JUMP  JUMPDEST]

        The bracketed tail runs only if that branch does not terminate.

        In the future, PC usage should be replaced by using RJUMP and RJUMPI
        """
        if if_true is None:
            if_true = Bytecode()
        if if_false is None:
            if_false = Bytecode()

        # Each jump is `PUSH1 n, PC, ADD, JUMP(I)`, landing on `PC + n`:
        #
        #   offset:  p-2      p    p+1  p+2      p+3
        #            PUSH1 n  PC   ADD  JUMP(I)  <skipped code>  JUMPDEST
        #
        # so `n = len(skipped code) + 3`.
        true_branch = Op.JUMPDEST + if_true
        skip_true = Op.JUMP(Op.ADD(Op.PC, len(true_branch) + 3))
        false_branch = if_false + skip_true
        condition_jump = Op.JUMPI(
            Op.ADD(Op.PC, len(false_branch) + 3), condition
        )
        join = Op.JUMPDEST

        instance = super().__new__(
            cls, condition_jump + false_branch + true_branch + join
        )

        # A branch that terminates never reaches the code that rejoins.
        instance._true_path_ = condition_jump + true_branch
        if not if_true.terminating:
            instance._true_path_ += join
        instance._false_path_ = condition_jump + if_false
        if not if_false.terminating:
            instance._false_path_ += skip_true + join
        return instance

    def branch(self, *, condition: bool) -> Bytecode:
        """
        Return the code this conditional runs for `condition`.
        """
        return self._true_path_ if condition else self._false_path_


class While(Bytecode):
    """Helper class used to generate while-loop bytecode."""

    def __new__(
        cls,
        *,
        body: Bytecode | Op,
        condition: Bytecode | Op | None = None,
    ) -> Self:
        """
        Assemble the loop bytecode.

        The condition nor the body can leave a stack item on the stack.
        """
        bytecode = Bytecode()
        bytecode += Op.JUMPDEST
        bytecode += body
        if condition is not None:
            bytecode += Op.JUMPI(
                Op.SUB(Op.PC, Op.PUSH4[len(body) + len(condition) + 6]),
                condition,
            )
        else:
            bytecode += Op.JUMP(Op.SUB(Op.PC, Op.PUSH4[len(body) + 6]))
        return super().__new__(cls, bytecode)


class WhileGas(Bytecode):
    """
    Helper class to generate a gas-bounded while-loop.

    Similar to While but automatically generates a condition that checks
    whether there is sufficient remaining gas for another iteration.
    """

    _iteration_cost: int

    def __new__(
        cls,
        *,
        body: Bytecode | Op,
        fork: Type[ForkOpcodeInterface],
        extra_gas: int = 0,
    ) -> Self:
        """
        Assemble the loop bytecode with an automatic gas check condition.

        The loop continues while the remaining gas exceeds the cost of one
        full iteration (body + loop overhead + extra_gas).
        """
        # Build a temporary While with a dummy condition of the same byte
        # length to calculate the real per-iteration gas cost.
        dummy_condition = Op.GT(Op.GAS, Op.PUSH4[0])
        dummy_loop = While(body=body, condition=dummy_condition)

        # After GAS reads the remaining gas, the exit path still executes
        # GT + PUSH4[offset] + PC + SUB + JUMPI. We must ensure enough gas
        # remains for this exit path after a full iteration, otherwise the
        # loop OOGs on exit instead of terminating cleanly.
        exit_overhead = (
            Op.GT + Op.PUSH4[0] + Op.PC + Op.SUB + Op.JUMPI
        ).gas_cost(fork)
        minimum_gas = dummy_loop.gas_cost(fork) + extra_gas + exit_overhead

        # Now build the real condition with the actual cost.
        condition = Op.GT(Op.GAS, Op.PUSH4[minimum_gas])
        bytecode = While(body=body, condition=condition)
        return super().__new__(cls, bytecode)


UNPAYABLE_GAS = 2**63
"""Gas charge beyond any limit expressible in the 64 bits gas is kept in."""

MAX_MEMORY_SIZE = 2**64
"""Largest memory size `GasConsumer` will ask a fork to price."""


def _memory_expansion(memory_size: int, previous_memory_size: int) -> Bytecode:
    """
    Return an `MSTORE8` that expands the memory to `memory_size` bytes.

    The memory sizes ride along as metadata so that `Bytecode.gas_cost`
    charges for the expansion.
    """
    return Op.MSTORE8(
        memory_size - 1,
        0,
        new_memory_size=memory_size,
        old_memory_size=previous_memory_size,
    )


def _unpayable_memory_size(fork: Fork, previous_memory_size: int) -> int:
    """
    Return a memory size whose expansion cannot be paid for at `fork`.

    Raise instead on a fork that caps the charge, since memory expansion is
    then no longer a way to run out of gas.
    """
    memory_expansion = fork.memory_expansion_gas_calculator()
    words = ceiling_division(previous_memory_size, 32) + 1
    while words * 32 <= MAX_MEMORY_SIZE:
        memory_size = words * 32
        cost = memory_expansion(
            new_bytes=memory_size, previous_bytes=previous_memory_size
        )
        if cost > UNPAYABLE_GAS:
            return memory_size
        words *= 2
    raise ValueError(
        f"{fork.name()} prices memory expansion too cheaply to run out of "
        "gas on it; the out-of-gas bytecode needs another mechanism"
    )


def _largest_expansion_within(
    gas: int, fork: Fork, previous_memory_size: int
) -> int:
    """
    Return the largest memory size whose expansion stays within `gas`.

    Return `previous_memory_size` when not even one more word fits.
    """

    def cost(words: int) -> int:
        return _memory_expansion(words * 32, previous_memory_size).gas_cost(
            fork
        )

    # Cost is strictly increasing in the word count: bracket, then bisect.
    low = ceiling_division(previous_memory_size, 32) + 1
    if cost(low) > gas:
        return previous_memory_size
    high = low * 2
    while cost(high) <= gas:
        high *= 2
    while low + 1 < high:
        middle = (low + high) // 2
        if cost(middle) <= gas:
            low = middle
        else:
            high = middle
    return low * 32


class GasConsumer(Bytecode):
    """
    Bytecode that consumes an exact amount of gas.

    A memory expansion burns the bulk of the target, and `JUMPDEST` opcodes
    cover the remainder its whole-word steps overshoot. The result leaves
    the stack untouched, does not halt, and costs no state gas.
    """

    gas: int | None
    """Gas target, or `None` for bytecode that runs out of gas."""

    memory_size: int
    """Memory size the consumer leaves the memory expanded to."""

    def __new__(
        cls,
        *,
        gas: int | None,
        fork: Fork,
        previous_memory_size: int = 0,
    ) -> Self:
        """
        Assemble bytecode that consumes exactly `gas` gas at `fork`.

        A `gas` of `None` asks instead for bytecode that always runs out of
        gas. Pass `previous_memory_size` when appending to code that has
        already expanded the memory.
        """
        if gas is None:
            memory_size = _unpayable_memory_size(fork, previous_memory_size)
            code = _memory_expansion(memory_size, previous_memory_size)
        else:
            if gas < 0:
                raise ValueError(f"negative gas target: {gas}")
            memory_size = _largest_expansion_within(
                gas, fork, previous_memory_size
            )
            code = Bytecode()
            if memory_size > previous_memory_size:
                code = _memory_expansion(memory_size, previous_memory_size)
            code += Op.JUMPDEST * (
                (gas - code.gas_cost(fork)) // Op.JUMPDEST.gas_cost(fork)
            )
            assert code.gas_cost(fork) == gas, (
                f"generated bytecode consumes {code.gas_cost(fork)} gas "
                f"instead of the requested {gas}"
            )

        instance = super().__new__(cls, code)
        instance.gas = gas
        instance.memory_size = memory_size
        return instance

    @classmethod
    def out_of_gas(cls, fork: Fork, *, previous_memory_size: int = 0) -> Self:
        """
        Return bytecode that always runs out of gas at `fork`.

        Pass `previous_memory_size` when appending to code that has already
        expanded the memory.
        """
        return cls(
            gas=None, fork=fork, previous_memory_size=previous_memory_size
        )


@dataclass(kw_only=True, slots=True)
class Case:
    """
    Small helper class to represent a single, generic case in a `Switch` cases
    list.
    """

    condition: Bytecode | Op
    action: Bytecode | Op
    terminating: bool | None = None

    @property
    def is_terminating(self) -> bool:
        """Returns whether the case is terminating."""
        return (
            self.terminating
            if self.terminating is not None
            else self.action.terminating
        )


class CalldataCase(Case):
    """
    Small helper class to represent a single case whose condition depends on
    the value of the contract's calldata in a Switch case statement.

    By default the calldata is read from position zero, but this can be
    overridden using `position`.

    The `condition` is generated automatically based on the `value` (and
    optionally `position`) and may not be set directly.
    """

    def __init__(
        self, value: int | str | Bytecode, position: int = 0, **kwargs: Any
    ) -> None:
        """Generate the condition base on `value` and `position`."""
        condition = Op.EQ(Op.CALLDATALOAD(position), value)
        super().__init__(condition=condition, **kwargs)


class Operands:
    """
    Supply operands as PUSH immediates or as successive calldata words.

    Build the code through an instance, then send `data` as the
    transaction's calldata. `Operands.push()` pushes each value as an
    immediate and leaves `data` empty. `Operands.calldata()` appends each
    value to `data` as a 32-byte word and reads it back with a
    `CALLDATALOAD`, in the order the values are requested. To run a test
    with both, mark it `with_all_operands` and request the `operands`
    fixture.

    Pitfalls when the operands come from calldata:

    - Each `CALLDATALOAD` offset is fixed when the code is built, counting
      from the start of `data`. Send `data` exactly as built: a prefix,
      such as a selector or an address word, shifts every word, so each
      load reads the wrong value. Extra data may only be appended.
    - `CALLDATALOAD` reads the calldata of the frame that runs it. If the
      operands are used in code reached through a CALL-family opcode, the
      caller must forward all of `data` as the call's input; init code run
      by CREATE or CREATE2 has no calldata at all.
    - Every call takes a new word, even for a repeated value, so use one
      instance per transaction and build that transaction's code through it
      only once.
    - A value must fit in a 256-bit word. A negative value is stored as its
      two's complement, as a PUSH of it would be.

    The two sources encode a value at different sizes (a PUSH of it against
    a `CALLDATALOAD`), so compute code offsets, such as jump targets, from
    the code built for the source in use.
    """

    class Source(StrEnum):
        """How operands reach the stack."""

        PUSH = "push"
        CALLDATA = "calldata"

    def __init__(self, source: Source) -> None:
        """Start with empty calldata."""
        self.source = source
        self.data = Bytes()

    @classmethod
    def push(cls) -> "Operands":
        """Return an instance that pushes each value as an immediate."""
        return cls(Operands.Source.PUSH)

    @classmethod
    def calldata(cls) -> "Operands":
        """Return an instance that reads each value from calldata."""
        return cls(Operands.Source.CALLDATA)

    def __call__(self, value: int) -> int | Bytecode:
        """Return `value` itself, or a load of it from fresh calldata."""
        if self.source == Operands.Source.PUSH:
            return value
        if self.source == Operands.Source.CALLDATA:
            offset = len(self.data)
            self.data = Bytes(self.data + Hash(value))
            return Op.CALLDATALOAD(offset)
        raise ValueError(f"Unknown operand source: {self.source}")


class Switch(Bytecode):
    """
    Helper class used to generate switch-case expressions in EVM bytecode.

    Switch-case behavior:
      - If no condition is met in the list of BytecodeCases
        conditions, the `default_action` bytecode is executed.

      - If multiple conditions are met, the action from the first valid
        condition is the only one executed.

      - There is no fall through; it is not possible to execute
        multiple actions.
    """

    default_action: Bytecode | Op | None
    """
    The default bytecode to execute; if no condition is met, this bytecode is
    executed.
    """

    cases: List[Case]
    """
    A list of Cases: The first element with a condition that
    evaluates to a non-zero value is the one that is executed.
    """

    _condition_paths_: List[Bytecode]
    """Code testing each case's condition, in the order they are tested."""

    _case_paths_: List[Bytecode]
    """Code each case runs once its condition holds."""

    _default_path_: Bytecode
    """Code the switch runs when no case's condition holds."""

    def __new__(
        cls,
        *,
        default_action: Bytecode | Op | None = None,
        cases: List[Case],
    ) -> Self:
        """
        Assemble the bytecode by looping over the list of cases and adding the
        necessary [R]JUMPI and JUMPDEST opcodes in order to replicate
        switch-case behavior.
        """
        # The length required to jump over subsequent actions to the final
        # JUMPDEST at the end of the switch-case block:
        #   - add 6 per case for the length of the JUMPDEST and
        #     JUMP(ADD(PC, action_jump_length)) bytecode
        #
        #   - add 3 to the total to account for this action's JUMP;
        #     the PC within the call requires a "correction" of 3.

        bytecode = Bytecode()

        # All conditions get prepended to this bytecode; if none are met, we
        # reach the default
        action_jump_length = sum(len(case.action) + 6 for case in cases) + 3
        bytecode = default_action + Op.JUMP(Op.ADD(Op.PC, action_jump_length))
        # The length required to jump over the default action and its JUMP
        # bytecode
        condition_jump_length = len(bytecode) + 3

        # Reversed: first case in the list has priority; it will become the
        # outer-most onion layer. We build up layers around the default_action,
        # after 1 iteration of the loop, a simplified representation of the
        # bytecode is:
        #
        # JUMPI(case[n-1].condition)
        # + default_action + JUMP()
        # + JUMPDEST + case[n-1].action + JUMP()
        #
        # and after n=len(cases) iterations:
        #
        # JUMPI(case[0].condition)
        # + JUMPI(case[1].condition)
        # ...
        # + JUMPI(case[n-1].condition) + default_action + JUMP() + JUMPDEST +
        # case[n-1].action + JUMP() + ... + JUMPDEST + case[1].action + JUMP()
        # + JUMPDEST + case[0].action + JUMP()
        # A terminating action never reaches the jump that rejoins the
        # cases, nor the jumpdest they rejoin at, so the code a case
        # runs is recorded apart from the code the switch holds.
        default_body = (
            default_action if default_action is not None else Bytecode()
        )
        default_path = default_body
        if not default_body.terminating:
            default_path = bytecode + Op.JUMPDEST

        condition_paths: List[Bytecode] = []
        case_paths: List[Bytecode] = []
        for case in reversed(cases):
            action = case.action
            action_jump_length -= len(action) + 6
            case_path = Op.JUMPDEST + action
            action = (
                Op.JUMPDEST
                + action
                + Op.JUMP(Op.ADD(Op.PC, action_jump_length))
            )
            if not case.is_terminating:
                case_path = action + Op.JUMPDEST
            condition = Op.JUMPI(
                Op.ADD(Op.PC, condition_jump_length), case.condition
            )
            # wrap the current case around the onion as its next layer
            bytecode = condition + bytecode + action
            condition_jump_length += len(condition) + len(action)
            condition_paths.append(condition)
            case_paths.append(case_path)

        bytecode += Op.JUMPDEST

        instance = super().__new__(cls, bytecode)
        instance.default_action = default_action
        instance.cases = cases
        instance._condition_paths_ = list(reversed(condition_paths))
        instance._case_paths_ = list(reversed(case_paths))
        instance._default_path_ = default_path
        return instance

    def branch(self, *, case: int | None = None) -> Bytecode:
        """
        Return the code this switch runs when `case` is the first case
        whose condition holds, or `None` for the default action.

        Only one case runs, so the whole bytecode's cost prices no
        path through the switch; price the branch this returns
        instead.
        """
        if case is None:
            tested, body = self._condition_paths_, self._default_path_
        else:
            tested = self._condition_paths_[: case + 1]
            body = self._case_paths_[case]
        path = Bytecode()
        for condition in tested:
            path += condition
        return path + body


class Create2PreimageLayout(Bytecode):
    """
    Set up the preimage in memory for CREATE2 address computation.

    Creates the standard memory layout required to compute a CREATE2 address
    using keccak256(0xFF ++ factory_address ++ salt ++ init_code_hash).

    Memory layout after execution:
    - MEM[offset + 0: offset + 32] = zero padding + factory_address (20 bytes)
    - MEM[offset + 11] = 0xFF prefix byte
    - MEM[offset + 32: offset + 64] = salt (32 bytes)
    - MEM[offset + 64: offset + 96] = init_code_hash (32 bytes)

    To compute the CREATE2 address, use: `.address_op` or
    `Op.SHA3(offset + 11, 85)`.
    The resulting hash's lower 20 bytes (bytes 12-31) form the address.
    """

    offset: int = 0

    def __new__(
        cls,
        *,
        factory_address: int | bytes | Bytecode,
        salt: int | bytes | Bytecode,
        init_code_hash: int | bytes | Bytecode,
        offset: int = 0,
        old_memory_size: int = 0,
    ) -> Self:
        """
        Assemble the bytecode that sets up the memory layout for CREATE2
        address computation.
        """
        required_size = offset + 96
        new_memory_size = max(old_memory_size, required_size)
        bytecode = (
            Op.MSTORE(offset=offset, value=factory_address)
            + Op.MSTORE8(offset=offset + 11, value=0xFF)
            + Op.MSTORE(offset=offset + 32, value=salt)
            + Op.MSTORE(
                offset=offset + 64,
                value=init_code_hash,
                # Gas accounting
                old_memory_size=old_memory_size,
                new_memory_size=new_memory_size,
            )
        )
        instance = super().__new__(cls, bytecode)
        instance.offset = offset
        return instance

    @property
    def salt_offset(self) -> int:
        """
        Return the salt memory offset of the preimage.
        """
        return self.offset + 32

    def address_op(self) -> Bytecode:
        """
        Return the bytecode that computes the CREATE2 address.
        """
        return Op.SHA3(
            offset=self.offset + 11,
            size=85,
            # Gas accounting
            data_size=85,
        )

    def increment_salt_op(self, increment: int = 1) -> Bytecode:
        """Return the bytecode that increments the current salt."""
        return Op.MSTORE(
            self.salt_offset,
            Op.ADD(Op.MLOAD(self.salt_offset), increment),
        )


def _dynamic_nonce_encode_bytecode(
    nonce: int | bytes | Bytecode,
    offset: int,
    old_memory_size: int = 0,
    new_memory_size: int = 0,
) -> Bytecode:
    """
    Generate branch-free bytecode to RLP-encode a nonce to memory.

    Support nonce range 1 to 2^64 - 1.  Nonce 0 is not handled
    because EIP-161 guarantees contract nonces start at 1.

    Use CLZ to derive the nonce byte length, then compute the
    RLP encoding and preimage size from it.

    Write RLP list prefix at offset+10, encoded nonce at offset+32,
    preimage_size at offset+64, and raw nonce at offset+96.
    """
    nonce_scratch = offset + 96
    byte_length_offset = offset + 64

    get_nonce = Op.MLOAD(nonce_scratch)
    stored_byte_length = Op.MLOAD(byte_length_offset)

    # Store raw nonce in scratch memory
    bytecode = Op.MSTORE(nonce_scratch, nonce)

    # byte_length = DIV(SUB(263, CLZ(n)), 8)
    # CLZ(1..255)=248..255 → 1, CLZ(256..65535)=240..247 → 2,
    # ... CLZ(2^56..2^64-1)=192..199 → 8
    bytecode += Op.MSTORE(
        byte_length_offset,
        Op.DIV(Op.SUB(263, Op.CLZ(get_nonce)), 8),
    )

    # Branch-free nonce RLP encoding (nonce >= 1) using
    # CLZ-derived byte_length:
    #
    # has_prefix     = GT(n, 127)
    # not_has_prefix = ISZERO(GT(n, 127))
    #
    # case_short = not_has_prefix * n        (nonce 1..127)
    # case_long  = has_prefix                (nonce 128+)
    #   * ((0x80 + byte_length) * 256^byte_length + n)
    # encoded    = case_short + case_long
    #
    # rlp_len = byte_length + ISZERO(byte_length)
    #         + GT(n, 127)
    #
    # Left-align in 32-byte MSTORE word:
    # mstore_value = encoded * 256^(32 - rlp_len)

    has_prefix = Op.GT(get_nonce, 127)
    not_has_prefix = Op.ISZERO(Op.GT(get_nonce, 127))

    case_short = Op.MUL(not_has_prefix, get_nonce)

    case_long = Op.MUL(
        has_prefix,
        Op.ADD(
            Op.MUL(
                Op.ADD(0x80, stored_byte_length),
                Op.EXP(256, stored_byte_length),
            ),
            get_nonce,
        ),
    )

    encoded = Op.ADD(case_short, case_long)

    rlp_len = Op.ADD(
        Op.ADD(stored_byte_length, Op.ISZERO(stored_byte_length)),
        Op.GT(get_nonce, 127),
    )
    mstore_value = Op.MUL(encoded, Op.EXP(256, Op.SUB(32, rlp_len)))

    # Store encoded nonce left-aligned (reads byte_length
    # from offset+64 before it is overwritten below)
    bytecode += Op.MSTORE(offset + 32, mstore_value)

    # Overwrite byte_length with preimage_size = 22 + rlp_len
    # EVM evaluates the MLOAD(offset+64) in the expression
    # before the MSTORE writes to the same address.
    preimage_size_offset = byte_length_offset
    bytecode += Op.MSTORE(
        preimage_size_offset,
        Op.ADD(
            22,
            Op.ADD(
                Op.ADD(stored_byte_length, Op.ISZERO(stored_byte_length)),
                Op.GT(get_nonce, 127),
            ),
        ),
    )

    # List prefix = 0xBF + preimage_size
    bytecode += Op.MSTORE8(
        offset + 10,
        Op.ADD(0xBF, Op.MLOAD(preimage_size_offset)),
        old_memory_size=old_memory_size,
        new_memory_size=new_memory_size,
    )

    return bytecode


class CreatePreimageLayout(Bytecode):
    """
    Set up the preimage in memory for CREATE address computation.

    Create the standard memory layout required to compute a CREATE
    address using keccak256(rlp.encode([sender_address, nonce])).

    Memory layout after execution:
    - MEM[offset + 10] = RLP list prefix byte
    - MEM[offset + 11] = 0x94 (RLP prefix for 20-byte string)
    - MEM[offset + 12: offset + 32] = sender_address (20 bytes)
    - MEM[offset + 32:] = RLP-encoded nonce bytes
    - MEM[offset + 64: offset + 96] = preimage_size
    - MEM[offset + 96: offset + 128] = raw nonce (scratch)

    Supported nonce range: 1 to 2^64 - 1. Requires Osaka
    (CLZ opcode).

    To compute the CREATE address, use `.address_op()`.
    The resulting hash's lower 20 bytes form the address.
    """

    offset: int = 0
    _preimage_size_offset: int = 0
    _nonce_scratch_offset: int = 0

    def __new__(
        cls,
        *,
        sender_address: int | bytes | Bytecode,
        nonce: int | bytes | Bytecode,
        offset: int = 0,
        old_memory_size: int = 0,
    ) -> Self:
        """
        Assemble the bytecode that sets up the memory layout for
        CREATE address computation.
        """
        required_size = offset + 128
        new_memory_size = max(old_memory_size, required_size)

        bytecode = Op.MSTORE(offset=offset, value=sender_address)
        bytecode += Op.MSTORE8(offset=offset + 11, value=0x94)
        bytecode += _dynamic_nonce_encode_bytecode(
            nonce,
            offset,
            old_memory_size=old_memory_size,
            new_memory_size=new_memory_size,
        )

        instance = super().__new__(cls, bytecode)
        instance.offset = offset
        instance._preimage_size_offset = offset + 64
        instance._nonce_scratch_offset = offset + 96
        return instance

    @property
    def nonce_offset(self) -> int:
        """Return the nonce memory offset of the preimage."""
        return self.offset + 32

    def address_op(self) -> Bytecode:
        """Return bytecode that computes the CREATE address."""
        address_mask = (1 << 160) - 1
        return Op.AND(
            address_mask,
            Op.SHA3(
                offset=self.offset + 10,
                size=Op.MLOAD(self._preimage_size_offset),
                data_size=25,
            ),
        )

    def set_nonce_op(self, nonce: int | Bytecode) -> Bytecode:
        """
        Re-encode a nonce and update the memory layout.

        Update the RLP list prefix, encoded nonce, and
        preimage_size in memory. The sender address and 0x94
        prefix are unchanged.
        """
        return _dynamic_nonce_encode_bytecode(nonce, self.offset)

    def increment_nonce_op(self, increment: int = 1) -> Bytecode:
        """
        Increment the nonce, re-encode, and update memory.

        Read the raw nonce from scratch memory, add the
        increment, and re-encode.
        """
        new_nonce = Op.ADD(Op.MLOAD(self._nonce_scratch_offset), increment)
        return _dynamic_nonce_encode_bytecode(new_nonce, self.offset)


class SequentialAddressLayout(Bytecode):
    """
    Set up sequential address iteration in memory.

    Store a starting address in a single memory word and provide methods
    to read the current address and advance to the next one.

    Memory layout after execution:
    - MEM[offset: offset + 32] = current address

    To obtain the address, use `.address_op()` which returns
    `Op.MLOAD(offset)`.
    """

    offset: int = 0
    _increment: int = 1

    def __new__(
        cls,
        *,
        starting_address: int | bytes | Bytecode = 0x1000,
        offset: int = 0,
        old_memory_size: int = 0,
        increment: int = 1,
    ) -> Self:
        """
        Assemble the bytecode that stores the starting address in memory.
        """
        required_size = offset + 32
        new_memory_size = max(old_memory_size, required_size)
        bytecode = Op.MSTORE(
            offset=offset,
            value=starting_address,
            # Gas accounting
            old_memory_size=old_memory_size,
            new_memory_size=new_memory_size,
        )
        instance = super().__new__(cls, bytecode)
        instance.offset = offset
        instance._increment = increment
        return instance

    def address_op(self) -> Bytecode:
        """Return bytecode that loads the current address from memory."""
        return Op.MLOAD(self.offset)

    def increment_address_op(self, increment: int | None = None) -> Bytecode:
        """Return bytecode that advances to the next address."""
        inc = increment if increment is not None else self._increment
        return Op.MSTORE(
            self.offset,
            Op.ADD(Op.MLOAD(self.offset), inc),
        )


class TxOutcome(Enum):
    """
    Expected outcome of a generated transaction.

    Under EIP-8037 the outcome decides how gas is billed: on success the
    sender pays execution plus state gas, on revert the runtime state gas is
    rolled back into the reservoir and refunded, and on an exceptional halt
    the whole declared gas limit burns in the execution dimension.
    """

    SUCCESS = auto()
    REVERT = auto()
    OUT_OF_GAS = auto()


class TransactionWithCost(Transaction):
    """Transaction object that can include the expected gas to be consumed."""

    execution_cost: int = Field(..., exclude=True)
    state_cost: int = Field(..., exclude=True)
    outcome: TxOutcome = Field(TxOutcome.SUCCESS, exclude=True)

    @property
    def gas_cost(self) -> int:
        """
        Gas billed to the sender, i.e. the value the receipt's
        `cumulativeGasUsed` reflects. Use for
        `expected_benchmark_gas_used`.

        On success this is the combined execution + state gas. On revert only
        the execution gas is billed (runtime state gas is refunded; intrinsic
        state gas, e.g. for authorizations, is not modeled here). On an
        exceptional halt the whole gas limit burns: the generators size
        out-of-gas transactions below the EIP-7825 cap, where the state
        reservoir is empty.
        """
        match self.outcome:
            case TxOutcome.REVERT:
                return self.execution_cost
            case TxOutcome.OUT_OF_GAS:
                return int(self.gas_limit)
            case _:
                return self.execution_cost + self.state_cost

    @property
    def block_gas_cost(self) -> int:
        """
        Return the gas this transaction contributes to the block-header gas.

        The block-header gas is the maximum across the independent gas
        dimensions (EIP-8037: `max(execution, state)`), not their sum, so this
        is the right per-transaction quantity for block-fitting decisions
        (e.g. how many transactions fit under a gas target). On revert only
        the execution gas lands; on an exceptional halt the whole gas limit
        lands in the execution dimension.

        Summing this over a block is exact only when a single dimension
        dominates every transaction uniformly (the common benchmark shape);
        for a mixed block the exact occupancy is
        `max(sum(execution_cost), sum(state_cost))`.
        """
        match self.outcome:
            case TxOutcome.REVERT:
                return self.execution_cost
            case TxOutcome.OUT_OF_GAS:
                return int(self.gas_limit)
            case _:
                return max(self.execution_cost, self.state_cost)


@dataclass(kw_only=True, slots=True)
class GasCaps:
    """
    Small helper class to represent multidimensional gas caps.
    """

    execution: int
    state: int | None
    gas_limit: int | None


TOP_FRAME_COST_KWARGS = ("contract_creation", "sends_value", "recipient_type")
"""
Keyword arguments that describe the transaction for gas-cost calculation but
are not ``Transaction`` fields. They feed the intrinsic and top-frame gas
calculators (e.g. ``recipient_type=RecipientType.DELEGATION_7702``) and must
be stripped before constructing the ``Transaction``.
"""


class IteratingBytecode(Bytecode):
    """
    Bytecode composed of distinct execution phases: setup, iteration, and
    cleanup.

    Some phases (warm_iterating and iterating_subcall) are analytical only and
    exist solely to model gas costs; they are not emitted in the final
    bytecode.
    """

    setup: Bytecode
    """Bytecode executed once at the beginning before iterations start."""
    iterating: Bytecode
    """Bytecode executed in the first iteration."""
    warm_iterating: Bytecode
    """
    Analytical bytecode representing subsequent iterations after the first
    (warm state).
    This bytecode is _not_ included in the final bytecode, and it's only
    used for the gas accounting properties of its opcodes and therefore gas
    calculation.
    """
    iterating_subcall: Bytecode | int
    """
    Analytical bytecode representing a subcall performed during each iteration.
    This bytecode is _not_ included in the final bytecode, and it's only
    used for gas calculation.

    The value can also be an integer, in which case it represents the gas cost
    of the subcall (e.g. the subcall is a precompiled contract)
    """
    cleanup: Bytecode
    """Bytecode executed once at the end after all iterations complete."""

    def __new__(
        cls,
        *,
        setup: Bytecode | None = None,
        iterating: Bytecode,
        cleanup: Bytecode | None = None,
        warm_iterating: Bytecode | None = None,
        iterating_subcall: Bytecode | int | None = None,
    ) -> Self:
        """
        Create a new iterating bytecode.

        Args:
            setup: Bytecode executed once at the beginning before
                iterations start.
            iterating: Bytecode executed in the first iteration.
            cleanup: Bytecode executed once at the end after all
                iterations complete.
            warm_iterating: Analytical bytecode representing subsequent
                iterations after the first (warm state).
            iterating_subcall: Analytical bytecode representing a subcall
                performed during each iteration. This bytecode is _not_
                included in the final bytecode, and it's only used for gas
                calculation. The value can also be an integer, in which case it
                represents the gas cost of the subcall (e.g. the subcall is a
                precompiled contract).

        Returns:
            A new IteratingBytecode instance.

        """
        instance = super(IteratingBytecode, cls).__new__(
            cls,
            setup + iterating + cleanup,
        )
        if setup is None:
            setup = Bytecode()
        instance.setup = setup
        instance.iterating = iterating
        if warm_iterating is None:
            instance.warm_iterating = iterating
        else:
            assert bytes(iterating) == bytes(warm_iterating), (
                "iterating and warm_iterating must have the same bytecode"
            )
            instance.warm_iterating = warm_iterating
        if iterating_subcall is None:
            instance.iterating_subcall = Bytecode()
        else:
            instance.iterating_subcall = iterating_subcall
        if cleanup is None:
            cleanup = Bytecode()
        instance.cleanup = cleanup
        return instance

    def iterating_subcall_gas_cost(
        self, *, fork: Type[ForkOpcodeInterface]
    ) -> int:
        """Return the gas cost of the iterating subcall."""
        if isinstance(self.iterating_subcall, int):
            return self.iterating_subcall
        return self.iterating_subcall.execution_cost(fork=fork)

    def iterating_subcall_state_gas_cost(
        self, *, fork: Type[ForkOpcodeInterface]
    ) -> int:
        """Return the gas cost of the iterating subcall."""
        if isinstance(self.iterating_subcall, int):
            return 0
        return self.iterating_subcall.state_cost(fork=fork)

    def iterating_subcall_reserve(
        self, *, fork: Type[ForkOpcodeInterface]
    ) -> int:
        """
        Return the gas reserve needed so that the last iterating subcall does
        not fail due to the 63/64 rule.

        Last iteration also contains state gas in case the reservoir is not
        active.
        """
        iterating_subcall_gas_cost = self.iterating_subcall_gas_cost(
            fork=fork
        ) + self.iterating_subcall_state_gas_cost(fork=fork)
        return (
            iterating_subcall_gas_cost * 64 // 63
        ) - iterating_subcall_gas_cost

    def execution_gas_cost_by_iteration_count(
        self, *, fork: Type[ForkOpcodeInterface], iteration_count: int
    ) -> int:
        """Return the cost of iterating through the bytecode N times."""
        loop_gas_cost = 0
        if iteration_count > 0:
            # Cold cost is just charged for the first iteration
            loop_gas_cost = self.iterating.execution_cost(fork=fork)
            # Warm cost is charged for all iterations except the first
            loop_gas_cost += self.warm_iterating.execution_cost(fork=fork) * (
                iteration_count - 1
            )
            # Subcall cost is charged for all iterations.
            loop_gas_cost += (
                self.iterating_subcall_gas_cost(fork=fork) * iteration_count
            )
        return (
            self.setup.execution_cost(fork=fork)
            + loop_gas_cost
            + self.cleanup.execution_cost(fork=fork)
        )

    def state_gas_cost_by_iteration_count(
        self, *, fork: Type[ForkOpcodeInterface], iteration_count: int
    ) -> int:
        """Return the cost of iterating through the bytecode N times."""
        loop_gas_cost = 0
        if iteration_count > 0:
            # Cold cost is just charged for the first iteration
            loop_gas_cost = self.iterating.state_cost(fork=fork)
            # Warm cost is charged for all iterations except the first
            loop_gas_cost += self.warm_iterating.state_cost(fork=fork) * (
                iteration_count - 1
            )
            # Subcall cost is charged for all iterations.
            loop_gas_cost += (
                self.iterating_subcall_state_gas_cost(fork=fork)
                * iteration_count
            )
        return (
            self.setup.state_cost(fork=fork)
            + loop_gas_cost
            + self.cleanup.state_cost(fork=fork)
        )

    def with_fixed_iteration_count(
        self, *, iteration_count: int
    ) -> "FixedIterationsBytecode":
        """
        Return a new FixedIterationsBytecode with the iteration count fixed.
        """
        return FixedIterationsBytecode(
            setup=self.setup,
            iterating=self.iterating,
            cleanup=self.cleanup,
            warm_iterating=self.warm_iterating,
            iterating_subcall=self.iterating_subcall,
            iteration_count=iteration_count,
        )

    # Methods to calculate transactions that call a contract containing the
    # iterating bytecode.

    def tx_execution_gas_cost_by_iteration_count(
        self,
        *,
        fork: Fork,
        iteration_count: int,
        start_iteration: int = 0,
        **intrinsic_cost_kwargs: Any,
    ) -> int:
        """
        Calculate the exact gas cost of a transaction calling the bytecode
        for a given number of iterations.

        The method accepts intrinsic gas cost kwargs to allow for the
        calculation of the intrinsic gas cost of the transaction.

        If any of the intrinsic gas cost kwarg is callable, it will be called
        with iteration_count and start_iteration as keyword arguments.
        """
        intrinsic_gas_cost_calc = fork.transaction_intrinsic_cost_calculator()
        if "data" in intrinsic_cost_kwargs:
            intrinsic_cost_kwargs["calldata"] = intrinsic_cost_kwargs.pop(
                "data"
            )
        if "authorization_list" in intrinsic_cost_kwargs:
            intrinsic_cost_kwargs["authorization_list_or_count"] = len(
                intrinsic_cost_kwargs.pop("authorization_list")
            )
        if "return_cost_deducted_prior_execution" not in intrinsic_cost_kwargs:
            intrinsic_cost_kwargs["return_cost_deducted_prior_execution"] = (
                True
            )
        for key, value in intrinsic_cost_kwargs.items():
            if callable(value):
                intrinsic_cost_kwargs[key] = value(
                    iteration_count=iteration_count,
                    start_iteration=start_iteration,
                )
        top_frame_gas = fork.transaction_top_frame_execution_gas(
            **{
                key: intrinsic_cost_kwargs[key]
                for key in TOP_FRAME_COST_KWARGS
                if key in intrinsic_cost_kwargs
            }
        )
        return (
            self.execution_gas_cost_by_iteration_count(
                fork=fork, iteration_count=iteration_count
            )
            + intrinsic_gas_cost_calc(**intrinsic_cost_kwargs)
            + top_frame_gas
        )

    def tx_gas_limit_by_iteration_count(
        self,
        *,
        fork: Fork,
        iteration_count: int,
        start_iteration: int = 0,
        include_state_gas_reservoir: bool,
        **intrinsic_cost_kwargs: Any,
    ) -> int:
        """
        Calculate the minimum gas limit of a transaction calling the bytecode
        for a given number of iterations.

        The gas limit is calculated by adding the required extra gas for the
        last iteration due to the 63/64 rule.
        """
        tx_gas_limit = self.tx_execution_gas_cost_by_iteration_count(
            fork=fork,
            iteration_count=iteration_count,
            start_iteration=start_iteration,
            **intrinsic_cost_kwargs,
        )
        tx_gas_limit += self.iterating_subcall_reserve(fork=fork)
        if include_state_gas_reservoir:
            tx_gas_limit += self.state_gas_cost_by_iteration_count(
                fork=fork, iteration_count=iteration_count
            )
        return tx_gas_limit

    def _iteration_count_exceeds_caps(
        self,
        fork: Fork,
        iteration_count: int,
        caps: GasCaps,
        start_iteration: int,
        **intrinsic_cost_kwargs: Any,
    ) -> bool:
        """
        Evaluate whether the iteration count exceeds any of the constraints.
        """
        tx_execution_gas_cost = self.tx_execution_gas_cost_by_iteration_count(
            fork=fork,
            iteration_count=iteration_count,
            start_iteration=start_iteration,
            **intrinsic_cost_kwargs,
        )

        if tx_execution_gas_cost > caps.execution:
            return True

        if caps.gas_limit is not None and (
            self.iterating_subcall_reserve(fork=fork) + tx_execution_gas_cost
            > caps.gas_limit
        ):
            return True

        if caps.state is not None and (
            self.state_gas_cost_by_iteration_count(
                fork=fork, iteration_count=iteration_count
            )
            > caps.state
        ):
            return True
        return False

    def _binary_search_iterations(
        self,
        *,
        fork: Fork,
        caps: GasCaps,
        start_iteration: int,
        **intrinsic_cost_kwargs: Any,
    ) -> Tuple[int, int, int]:
        """
        Binary search for the maximum iterations that fit within the execution
        gas, state gas and gas limit cap constraints.
        """
        if self._iteration_count_exceeds_caps(
            fork=fork,
            iteration_count=1,
            caps=caps,
            start_iteration=start_iteration,
            **intrinsic_cost_kwargs,
        ):
            raise ValueError(
                "Single iteration gas cost is greater than gas constraints."
            )
        low = 1
        high = 2

        # Exponential search to find upper bound
        while not self._iteration_count_exceeds_caps(
            fork=fork,
            iteration_count=high,
            caps=caps,
            start_iteration=start_iteration,
            **intrinsic_cost_kwargs,
        ):
            low = high
            high *= 2

        # Binary search for exact fit
        while low < high:
            mid = (low + high) // 2

            if self._iteration_count_exceeds_caps(
                fork=fork,
                iteration_count=mid,
                caps=caps,
                start_iteration=start_iteration,
                **intrinsic_cost_kwargs,
            ):
                high = mid
            else:
                low = mid + 1

        best_iterations = low - 1
        best_iterations_execution_gas = (
            self.tx_execution_gas_cost_by_iteration_count(
                fork=fork,
                iteration_count=best_iterations,
                start_iteration=start_iteration,
                **intrinsic_cost_kwargs,
            )
        )
        best_iterations_state_gas = self.state_gas_cost_by_iteration_count(
            fork=fork, iteration_count=best_iterations
        )
        return (
            best_iterations,
            best_iterations_execution_gas,
            best_iterations_state_gas,
        )

    def tx_iterations_by_gas_limit(
        self,
        *,
        fork: Fork,
        gas_limit: int,
        start_iteration: int = 0,
        outcome: TxOutcome = TxOutcome.SUCCESS,
        **intrinsic_cost_kwargs: Any,
    ) -> Generator[int, None, None]:
        """
        Calculate the number of iterations needed to reach the given a
        gas-to-be-used value.

        Each element of the returned list represents the number of iterations
        for a single transaction.

        If the fork's transaction gas limit cap is not `None`, the returned
        list will contain one item per transaction that represents the
        iteration count for that transaction, and no transaction will exceed
        the gas limit cap.

        The gas each transaction counts against the budget follows its
        expected outcome (see `TransactionWithCost.block_gas_cost`): the
        max-dimension gas on success, the execution gas only on revert (state
        gas is refunded), and the whole gas limit including the subcall
        reserve on out-of-gas.
        """
        gas_limit_cap = fork.transaction_gas_limit_cap()
        remaining_gas = gas_limit
        # An out-of-gas transaction burns its whole gas limit, including
        # the 63/64 subcall reserve, so the reserve counts against the
        # budget too.
        reserve = (
            self.iterating_subcall_reserve(fork=fork)
            if outcome is TxOutcome.OUT_OF_GAS
            else 0
        )

        def current_caps() -> GasCaps:
            return GasCaps(
                execution=remaining_gas - reserve,
                # State gas only counts against the block budget when the
                # transaction succeeds; on revert or halt it is refunded.
                state=(
                    remaining_gas if outcome is TxOutcome.SUCCESS else None
                ),
                gas_limit=gas_limit_cap,
            )

        while not self._iteration_count_exceeds_caps(
            fork=fork,
            iteration_count=1,
            caps=current_caps(),
            start_iteration=start_iteration,
            **intrinsic_cost_kwargs,
        ):
            # Binary search for the maximum number of iterations that fits
            # within remaining_gas
            (
                best_iterations,
                best_iterations_execution_gas,
                best_iterations_state_gas,
            ) = self._binary_search_iterations(
                fork=fork,
                caps=current_caps(),
                start_iteration=start_iteration,
                **intrinsic_cost_kwargs,
            )
            yield best_iterations
            match outcome:
                case TxOutcome.REVERT:
                    remaining_gas -= best_iterations_execution_gas
                case TxOutcome.OUT_OF_GAS:
                    remaining_gas -= best_iterations_execution_gas + reserve
                case _:
                    remaining_gas -= max(
                        best_iterations_execution_gas,
                        best_iterations_state_gas,
                    )
            start_iteration += best_iterations

    @staticmethod
    def _intrinsic_cost_is_constant(
        intrinsic_cost_kwargs: Dict[str, Any],
    ) -> bool:
        """If none of the kwarg values is callable, return True."""
        for _, value in intrinsic_cost_kwargs.items():
            if callable(value):
                return False
        return True

    def tx_iterations_by_total_iteration_count(
        self,
        *,
        fork: Fork,
        total_iterations: int,
        start_iteration: int = 0,
        **intrinsic_cost_kwargs: Any,
    ) -> Generator[int, None, None]:
        """
        Calculate how to split a total number of iterations across multiple
        transactions so that each transaction fits within the gas limit cap.

        Returns a list where each element represents the number of iterations
        for that transaction, and the sum equals total_iterations.
        """
        gas_limit_cap = fork.transaction_gas_limit_cap()
        if gas_limit_cap is None:
            # No limit, all iterations fit in a single transaction.
            yield total_iterations
            return
        remaining_iterations = total_iterations
        best_iterations: int | None = None
        constant_intrinsic_gas_cost = self._intrinsic_cost_is_constant(
            intrinsic_cost_kwargs
        )

        while remaining_iterations > 0:
            if best_iterations is None or not constant_intrinsic_gas_cost:
                best_iterations, _, _ = self._binary_search_iterations(
                    fork=fork,
                    caps=GasCaps(
                        execution=gas_limit_cap,
                        state=None,
                        gas_limit=gas_limit_cap,
                    ),
                    start_iteration=start_iteration,
                    **intrinsic_cost_kwargs,
                )
            if best_iterations >= remaining_iterations:
                yield remaining_iterations
                return
            else:
                yield best_iterations
                remaining_iterations -= best_iterations
                start_iteration += best_iterations

    # Transaction generators that call the iterating bytecode with given
    # limits.

    def transactions_by_gas_limit(
        self,
        *,
        fork: Fork,
        gas_limit: int,
        start_iteration: int = 0,
        sender: EOA,
        to: Address | None,
        tx_gas_limit_delta: int = 0,
        outcome: TxOutcome = TxOutcome.SUCCESS,
        **tx_kwargs: Any,
    ) -> Generator[TransactionWithCost, None, None]:
        """
        Generate a list of transactions calling the bytecode with a given gas
        limit.

        The method accepts all keyword arguments that can be passed to the
        `Transaction` constructor.

        If any of the keyword arguments is callable, it will be called with
        iteration_count and start_iteration as keyword arguments.
        E.g. when the calldata that needs to be passed to the iterating
        bytecode changes with each iteration, the calldata can be generated
        dynamically by passing a callable to the calldata keyword argument.

        The returned object also contains an extra field with the expected
        gas cost of the transaction by the end of execution, billed
        according to `outcome`.

        Out-of-gas transactions are sized without the state gas allowance,
        so the whole gas limit burns as execution gas and the billed amount is
        exact; the caller must still make the bytecode inexhaustible (e.g.
        with a negative `tx_gas_limit_delta` or a loop with no exit).
        """
        intrinsic_cost_kwargs = tx_kwargs.copy()

        if "calldata" in tx_kwargs:
            tx_kwargs["data"] = tx_kwargs.pop("calldata")
        if "return_cost_deducted_prior_execution" in tx_kwargs:
            tx_kwargs.pop("return_cost_deducted_prior_execution")
        for cost_only_key in TOP_FRAME_COST_KWARGS:
            tx_kwargs.pop(cost_only_key, None)
        for iteration_count in self.tx_iterations_by_gas_limit(
            fork=fork,
            gas_limit=gas_limit,
            start_iteration=start_iteration,
            outcome=outcome,
            **intrinsic_cost_kwargs,
        ):
            tx_gas_limit = self.tx_gas_limit_by_iteration_count(
                fork=fork,
                iteration_count=iteration_count,
                start_iteration=start_iteration,
                include_state_gas_reservoir=(
                    outcome is not TxOutcome.OUT_OF_GAS
                ),
                **intrinsic_cost_kwargs,
            )
            tx_execution_cost = self.tx_execution_gas_cost_by_iteration_count(
                fork=fork,
                iteration_count=iteration_count,
                start_iteration=start_iteration,
                **intrinsic_cost_kwargs,
            )
            tx_state_cost = self.state_gas_cost_by_iteration_count(
                fork=fork, iteration_count=iteration_count
            )
            current_tx_kwargs = tx_kwargs.copy()

            for key, value in current_tx_kwargs.items():
                if callable(value):
                    current_tx_kwargs[key] = value(
                        iteration_count=iteration_count,
                        start_iteration=start_iteration,
                    )
            yield TransactionWithCost(
                to=to,
                gas_limit=tx_gas_limit + tx_gas_limit_delta,
                sender=sender,
                execution_cost=tx_execution_cost,
                state_cost=tx_state_cost,
                outcome=outcome,
                **current_tx_kwargs,
            )
            start_iteration += iteration_count

    def transactions_by_total_iteration_count(
        self,
        *,
        fork: Fork,
        total_iterations: int,
        start_iteration: int = 0,
        sender: EOA,
        to: Address | None,
        tx_gas_limit_delta: int = 0,
        **tx_kwargs: Any,
    ) -> Generator[TransactionWithCost, None, None]:
        """
        Generate a list of transactions calling the bytecode with a given
        total iteration count.

        The method accepts all keyword arguments that can be passed to the
        `Transaction` constructor.

        If any of the keyword arguments is callable, it will be called with
        iteration_count and start_iteration as keyword arguments.
        E.g. when the calldata that needs to be passed to the iterating
        bytecode changes with each iteration, the calldata can be generated
        dynamically by passing a callable to the calldata keyword argument.

        The returned object also contains an extra field with the expected
        gas cost of the transaction by the end of execution.
        """
        intrinsic_cost_kwargs = tx_kwargs.copy()

        if "calldata" in tx_kwargs:
            tx_kwargs["data"] = tx_kwargs.pop("calldata")
        if "return_cost_deducted_prior_execution" in tx_kwargs:
            tx_kwargs.pop("return_cost_deducted_prior_execution")
        for cost_only_key in TOP_FRAME_COST_KWARGS:
            tx_kwargs.pop(cost_only_key, None)
        for iteration_count in self.tx_iterations_by_total_iteration_count(
            fork=fork,
            total_iterations=total_iterations,
            start_iteration=start_iteration,
            **intrinsic_cost_kwargs,
        ):
            tx_gas_limit = self.tx_gas_limit_by_iteration_count(
                fork=fork,
                iteration_count=iteration_count,
                start_iteration=start_iteration,
                include_state_gas_reservoir=True,
                **intrinsic_cost_kwargs,
            )
            tx_execution_cost = self.tx_execution_gas_cost_by_iteration_count(
                fork=fork,
                iteration_count=iteration_count,
                start_iteration=start_iteration,
                **intrinsic_cost_kwargs,
            )
            tx_state_cost = self.state_gas_cost_by_iteration_count(
                fork=fork, iteration_count=iteration_count
            )
            current_tx_kwargs = tx_kwargs.copy()

            for key, value in current_tx_kwargs.items():
                if callable(value):
                    current_tx_kwargs[key] = value(
                        iteration_count=iteration_count,
                        start_iteration=start_iteration,
                    )
            yield TransactionWithCost(
                to=to,
                gas_limit=tx_gas_limit + tx_gas_limit_delta,
                sender=sender,
                execution_cost=tx_execution_cost,
                state_cost=tx_state_cost,
                **current_tx_kwargs,
            )
            start_iteration += iteration_count


class FixedIterationsBytecode(IteratingBytecode):
    """
    Bytecode that contains a setup phase, an iterating phase, and a cleanup
    phase, with a fixed number of iterations.

    This type can be used in place of a normal Bytecode and will return the
    appropriate gas cost for the given number of iterations.
    """

    iteration_count: int
    """The fixed number of times the iterating bytecode will be executed."""

    def __new__(
        cls,
        *,
        setup: Bytecode,
        iterating: Bytecode,
        cleanup: Bytecode,
        iteration_count: int,
        warm_iterating: Bytecode | None = None,
        iterating_subcall: Bytecode | int | None = None,
    ) -> Self:
        """
        Create a new FixedIterationsBytecode instance.

        Args:
            setup: Bytecode executed once at the beginning before
                iterations start.
            iterating: Bytecode executed in the first iteration.
            cleanup: Bytecode executed once at the end after all
                iterations complete.
            iteration_count: The fixed number of times the iterating
                bytecode will be executed.
            warm_iterating: Bytecode executed in subsequent iterations
                after the first. If None, uses the same bytecode as
                iterating.
            iterating_subcall: Analytical bytecode representing a subcall
                performed during each iteration. This bytecode is _not_
                included in the final bytecode, and it's only used for gas
                calculation. The value can also be an integer, in which case it
                represents the gas cost of the subcall (e.g. the subcall is a
                precompiled contract).

        Returns:
            A new FixedIterationsBytecode instance.

        """
        instance = super(FixedIterationsBytecode, cls).__new__(
            cls,
            setup=setup,
            iterating=iterating,
            cleanup=cleanup,
            warm_iterating=warm_iterating,
            iterating_subcall=iterating_subcall,
        )
        instance.iteration_count = iteration_count
        return instance

    def gas_cost(self, fork: Type[ForkOpcodeInterface]) -> int:
        """Return the cost of iterating through the bytecode N times."""
        return self.execution_gas_cost_by_iteration_count(
            fork=fork,
            iteration_count=self.iteration_count,
        ) + self.state_gas_cost_by_iteration_count(
            fork=fork,
            iteration_count=self.iteration_count,
        )
