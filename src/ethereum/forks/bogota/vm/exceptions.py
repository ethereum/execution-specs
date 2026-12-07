"""
Ethereum Virtual Machine (EVM) Exceptions.

.. contents:: Table of Contents
    :backlinks: none
    :local:

Introduction
------------

Exceptions which cause the EVM to halt exceptionally.
"""

from ethereum.exceptions import EthereumException


class ExceptionalHalt(EthereumException):
    """
    Indicates that the EVM has experienced an exceptional halt. This causes
    execution to immediately end with all gas being consumed.
    """


class Revert(EthereumException):
    """
    Raised by the `REVERT` opcode.

    Unlike other EVM exceptions this does not result in the consumption of all
    gas.
    """

    pass


class StackUnderflowError(ExceptionalHalt):
    """
    Occurs when a pop is executed on an empty stack.
    """

    pass


class StackOverflowError(ExceptionalHalt):
    """
    Occurs when a push is executed on a stack at max capacity.
    """

    pass


class OutOfGasError(ExceptionalHalt):
    """
    Occurs when an operation costs more than the amount of gas left in the
    frame.
    """

    pass


class InvalidOpcode(ExceptionalHalt):
    """
    Raised when an invalid opcode is encountered.
    """

    code: int

    def __init__(self, code: int) -> None:
        super().__init__(code)
        self.code = code


class InvalidJumpDestError(ExceptionalHalt):
    """
    Occurs when the destination of a jump operation doesn't meet any of the
    following criteria.

      * The jump destination is less than the length of the code.
      * The jump destination should have the `JUMPDEST` opcode (0x5B).
      * The jump destination shouldn't be part of the data corresponding to
        `PUSH-N` opcodes.
    """


class StackDepthLimitError(ExceptionalHalt):
    """
    Raised when the message depth is greater than `1024`.
    """

    pass


class WriteInStaticContext(ExceptionalHalt):
    """
    Raised when an attempt is made to modify the state while operating inside
    of a STATICCALL context.
    """

    pass


class CodeChangeInSystemContract(ExceptionalHalt):
    """
    Raised when an attempt is made to replace the code of a system contract.
    """

    pass


class CodeChangeInDelegatedContext(ExceptionalHalt):
    """
    Raised when `SETCODEFROM` executes code other than the current account's
    own code (regular code, EIP-7702 delegate code, or its own initcode).
    """

    pass


class CodeAdoptionWithReturnData(ExceptionalHalt):
    """
    Raised when contract creation finishes with both a pending `SETCODEFROM`
    code hash and non-empty initcode return data (EIP-8298).
    """

    pass


class OutOfBoundsRead(ExceptionalHalt):
    """
    Raised when an attempt was made to read data beyond the
    boundaries of the buffer.
    """

    pass


class InvalidParameter(ExceptionalHalt):
    """
    Raised when invalid parameters are passed.
    """

    pass


class InvalidContractPrefix(ExceptionalHalt):
    """
    Raised when the new contract code starts with 0xEF.
    """

    pass


class AddressCollision(ExceptionalHalt):
    """
    Raised when the new contract address has a collision.
    """

    pass


class NonceOverflow(ExceptionalHalt):
    """
    Raised when a payment approval would increment the sender's account
    nonce past the largest nonce sequence.
    """

    pass


class KZGProofError(ExceptionalHalt):
    """
    Raised when the point evaluation precompile can't verify a proof.
    """

    pass


class CallToProtocolVerifier(ExceptionalHalt):
    """
    Raised when a message call targets a protocol verifier, a claim-only
    address that is valid only as the verifier of a proof frame.
    """

    pass


class InvalidInPureContext(ExceptionalHalt):
    """
    Raised when a proof frame's verifier, running in the pure context,
    executes an instruction the pure context does not admit, or calls an
    account other than an active precompile, or a precompile that reads
    state.
    """

    pass
