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


class SelfDelegateWithoutDelegation(ExceptionalHalt):
    """
    Raised when `SETSELFDELEGATE` executes for an account whose code is not
    a delegation indicator and that is not being created (EIP-7851).
    """

    pass


class SelfDelegateToZeroAddress(ExceptionalHalt):
    """
    Raised when `SETSELFDELEGATE` names the zero address as the delegate
    (EIP-7851), which would otherwise clear the delegation and restore
    the ECDSA key.
    """

    pass


class ReturnedCodeWithPendingDelegation(ExceptionalHalt):
    """
    Raised when initcode returns data although `SETSELFDELEGATE` recorded
    a delegation indicator for the account being created (EIP-7851): the
    creation deposits the indicator and cannot deposit the data as well.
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


class KZGProofError(ExceptionalHalt):
    """
    Raised when the point evaluation precompile can't verify a proof.
    """

    pass


class SenderNonceOverflowError(ExceptionalHalt):
    """
    Raised when `APPROVE` would approve payment while the frame
    transaction sender's nonce is already at its maximum, leaving no room
    for the approval's increment.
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
