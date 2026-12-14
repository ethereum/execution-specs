"""Loop-construction helpers for benchmark attack contracts."""

from execution_testing import Bytecode, Fork, Op

# Standard While-loop decrement-and-test condition.
#
# Expects the iteration counter on top of the stack:
#   [counter] → SUB(counter, 1) → continue if nonzero
DECREMENT_COUNTER_CONDITION = (
    Op.PUSH1(1) + Op.SWAP1 + Op.SUB + Op.DUP1 + Op.ISZERO + Op.ISZERO
)


def looped_opcode_count(
    opcode: Op, attack_block: Bytecode, gas: int, fork: Fork
) -> int:
    """
    Return about how many times `opcode` runs when a loop repeats
    `attack_block` until `gas` runs out.

    The loop's own jumps and calls are left out: they cost a few percent
    of the gas, within the tolerance of the benchmark's opcode count.
    """
    per_block = sum(op == opcode for op in attack_block.opcode_list)
    assert per_block > 0, f"the attack block never runs {opcode}"
    return gas * per_block // attack_block.gas_cost(fork)
