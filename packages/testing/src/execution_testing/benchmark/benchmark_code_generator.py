"""
Benchmark code generator classes for creating
optimized bytecode patterns.
"""

from dataclasses import dataclass, field
from typing import Iterable

from execution_testing.base_types import Address, Storage
from execution_testing.forks import Fork
from execution_testing.specs.benchmark import BenchmarkCodeGenerator
from execution_testing.test_types import Alloc
from execution_testing.vm import Bytecode, Op

STATE_CHANGING_OPCODES = (
    Op.SSTORE,
    Op.TSTORE,
    Op.CREATE,
    Op.CREATE2,
    Op.CALL,
    Op.SELFDESTRUCT,
    Op.LOG0,
    Op.LOG1,
    Op.LOG2,
    Op.LOG3,
    Op.LOG4,
)
"""
Opcodes that fault inside a static context (EIP-214), so a target using
one must be entered via CALL rather than STATICCALL. CALLCODE is
excluded: EIP-214 exempts it even with a non-zero value. CALL is kept
unconditionally; it only faults when it sends value, but the value is
not always statically known, so treating every CALL as state-changing
is the conservative choice: it can only widen a STATICCALL wrapper to
CALL, never break a benchmark.
"""


@dataclass(kw_only=True)
class JumpLoopGenerator(BenchmarkCodeGenerator):
    """
    Generates bytecode that loops execution using JUMP operations.

    `attack_block` is either one block, repeated to fill the code, or an
    iterable of blocks (e.g. with different operands), taken in order
    until the next one does not fit or they run out. The code is built
    once, so a generator works.
    """

    attack_block: Bytecode | Iterable[Bytecode]
    contract_balance: int = 0
    contract_storage: Storage = field(default_factory=Storage)

    def deploy_contracts(self, *, pre: Alloc, fork: Fork) -> Address:
        """Deploy the looping contract."""
        # Benchmark Test Structure:
        # setup + JUMPDEST +
        # attack + attack + ... + attack +
        # cleanup + JUMP(setup_length)
        code = self.generate_repeated_code(
            repeated_code=self.attack_block,
            setup=self.setup,
            cleanup=self.cleanup,
            fork=fork,
        )
        self._contract_address = pre.deploy_contract(
            code=code,
            balance=self.contract_balance,
            storage=self.contract_storage,
        )
        return self._contract_address


@dataclass(kw_only=True)
class ExtCallGenerator(BenchmarkCodeGenerator):
    """
    Generates bytecode that fills the contract to
    maximum allowed code size.
    """

    attack_block: Bytecode
    contract_balance: int = 0

    def uses_state_changing_opcode(self) -> bool:
        """
        Return whether the setup or attack block contains an opcode that
        is illegal in a static context, in which case the target contract
        must be entered via CALL instead of STATICCALL (a STATICCALL'd
        frame faults on the first such opcode and executes nothing).
        """
        target_code = bytes(self.setup) + bytes(self.attack_block)
        return any(
            bytes(opcode) in target_code for opcode in STATE_CHANGING_OPCODES
        )

    def deploy_contracts(self, *, pre: Alloc, fork: Fork) -> Address:
        """Deploy both target and caller contracts."""
        # Benchmark Test Structure:
        # There are two contracts:
        # 1. The target contract that executes certain operation
        #    but not loop (e.g. PUSH)
        # 2. The loop contract that calls the target contract in a loop

        attack_block_stack_delta = (
            self.attack_block.pushed_stack_items
            - self.attack_block.popped_stack_items
        )
        assert attack_block_stack_delta >= 0, (
            "attack block stack delta must be non-negative"
        )

        setup_stack_delta = (
            self.setup.pushed_stack_items - self.setup.popped_stack_items
        )
        assert setup_stack_delta >= 0, "setup stack delta must be non-negative"

        # Account for setup code length when calculating max iterations
        available_space = fork.max_code_size() - len(self.setup)
        max_iterations = (
            available_space // len(self.attack_block)
            if len(self.attack_block) > 0
            else 0
        )
        max_stack_height = fork.max_stack_height() - setup_stack_delta

        if attack_block_stack_delta > 0:
            max_iterations = min(
                max_stack_height // attack_block_stack_delta, max_iterations
            )

        code = self.setup + self.attack_block * max_iterations
        # Pad the code to the maximum code size.
        if self.code_padding_opcode is not None:
            padding_size = fork.max_code_size() - len(code) - 1
            if padding_size > 0:
                code += Op.STOP + self.code_padding_opcode * padding_size

        self._validate_code_size(code, fork)

        # Deploy target contract that contains the actual attack block
        self._target_contract_address = pre.deploy_contract(
            code=code,
            balance=self.contract_balance,
        )

        # Create caller contract that repeatedly calls the target contract
        # attack = POP(
        #             (STATIC)CALL(GAS, target_contract_address, ...)
        #          )
        #
        # setup + JUMPDEST + attack + attack + ... + attack +
        # JUMP(setup_length)
        #
        # The target must be entered via CALL when it contains
        # state-changing opcodes: a STATICCALL'd frame faults on the
        # first one and the target executes nothing.
        # A state-changing target must be entered via CALL, not STATICCALL.
        # CALL takes a value argument STATICCALL lacks; push the zero value
        # with PUSH0, one gas cheaper than the default PUSH1 0x00.
        if self.uses_state_changing_opcode():
            wrapper_call = Op.CALL(
                gas=Op.GAS,
                address=self._target_contract_address,
                value=Op.PUSH0,
                args_offset=Op.PUSH0,
                args_size=Op.CALLDATASIZE,
                ret_offset=Op.PUSH0,
                ret_size=Op.PUSH0,
            )
        else:
            wrapper_call = Op.STATICCALL(
                gas=Op.GAS,
                address=self._target_contract_address,
                args_offset=Op.PUSH0,
                args_size=Op.CALLDATASIZE,
                ret_offset=Op.PUSH0,
                ret_size=Op.PUSH0,
            )
        code_sequence = Op.POP(wrapper_call)

        caller_code = self.generate_repeated_code(
            setup=Op.CALLDATACOPY(Op.PUSH0, Op.PUSH0, Op.CALLDATASIZE),
            repeated_code=code_sequence,
            cleanup=self.cleanup,
            fork=fork,
        )

        self._contract_address = pre.deploy_contract(code=caller_code)
        return self._contract_address
