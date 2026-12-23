"""
Static validity tests for
[EIP-8141: Frame Transaction](https://eips.ethereum.org/EIPS/eip-8141).

Each case starts from a minimal valid frame transaction — a single
`VERIFY` frame approving execution and payment against the sender's
default code — and applies one variation that violates a static
validity rule, or sits exactly on its boundary.

Every rule in this module is decidable from the transaction alone, so
each case fills in two formats. The state test verifies the expected
verdict against the reference implementation at fill time and pins the
absence of side effects. The transaction test pins the verdict itself:
the blockchain fixtures derived from the state test cannot — a block
carrying a wrongly-accepted transaction is invalid for a second reason,
its header committing to the rejection, so it is discarded whether or
not the implementation enforces the rule — and a transaction fixture
is recorded without a reference-implementation check, so sharing the
state test's cases is what keeps its expectations honest.

Rules that also need block context or pre-state are in
`test_admission_validity.py`.
"""

from typing import Any, Callable, Dict, List, Optional, Union

import pytest
from execution_testing import (
    EOA,
    Account,
    Address,
    Alloc,
    Bytes,
    Environment,
    Fork,
    Frame,
    Hash,
    Op,
    StateTestFiller,
    Transaction,
    TransactionException,
    TransactionTestFiller,
)
from execution_testing.test_types import (
    ChainConfigDefaults,
    TransactionDefaults,
)

from .helpers import fee_budget, floor_binding_padding
from .spec import Spec, ref_spec_8141

REFERENCE_SPEC_GIT_PATH = ref_spec_8141.git_path
REFERENCE_SPEC_VERSION = ref_spec_8141.version

pytestmark = pytest.mark.valid_from("Bogota")


def blob_hash(version: int, index: int = 0) -> Hash:
    """Return a versioned hash with the given version byte."""
    return Hash(bytes([version]) + index.to_bytes(31, "big"))


TX_FIELD_CASES = [
    pytest.param(
        dict(chain_id=ChainConfigDefaults.chain_id + 1),
        TransactionException.INVALID_CHAINID,
        id="chain_id_mismatch",
        marks=pytest.mark.exception_test,
    ),
    pytest.param(
        # Another chain's id, which matches this chain's in its low 64
        # bits. A client that reads the field as 64 bits wide cannot
        # decode it.
        dict(chain_id=ChainConfigDefaults.chain_id + 2**64),
        [
            TransactionException.INVALID_CHAINID,
            TransactionException.TYPE_6_FIELD_WIDTH_EXCEEDED,
        ],
        id="chain_id_above_64_bits",
        marks=pytest.mark.exception_test,
    ),
    pytest.param(
        # The nonce must leave room for the post-execution
        # increment, so 2**64 - 1 is already invalid. The state test
        # gives the sender that nonce, so the transaction breaks no
        # other rule.
        dict(nonce=2**64 - 1),
        TransactionException.NONCE_IS_MAX,
        id="nonce_overflow",
        marks=[pytest.mark.exception_test, pytest.mark.pre_alloc_mutable],
    ),
    pytest.param(
        # The list is reserved for keyed nonces (EIP-8250) and must be
        # empty: even the zero key is rejected.
        dict(nonce_keys=[0]),
        TransactionException.TYPE_6_INVALID_FRAME_FORMAT,
        id="nonce_keys_zero_key",
        marks=pytest.mark.exception_test,
    ),
    pytest.param(
        dict(nonce_keys=[1, 2]),
        TransactionException.TYPE_6_INVALID_FRAME_FORMAT,
        id="nonce_keys_two_keys",
        marks=pytest.mark.exception_test,
    ),
    pytest.param(
        # Two rules are broken and neither can be avoided: the list
        # must be empty, and a key wider than 256 bits never decodes. A
        # client that cannot decode the key cannot read a block body
        # holding it, so it gives no verdict over devp2p.
        dict(nonce_keys=[2**256]),
        [
            TransactionException.TYPE_6_INVALID_FRAME_FORMAT,
            TransactionException.TYPE_6_FIELD_WIDTH_EXCEEDED,
        ],
        id="nonce_keys_key_out_of_range",
        marks=pytest.mark.exception_test,
    ),
    pytest.param(
        # Both fee fields must fit 128 bits, so no fee product overflows
        # 256 bits.
        dict(max_fee=2**128),
        TransactionException.GASPRICE_OVERFLOW,
        id="max_fee_above_128_bits",
        marks=pytest.mark.exception_test,
    ),
    pytest.param(
        # Clients decode both fee fields to 256 bits, so a wider value
        # is a decoding error there, not a validity one.
        dict(max_fee=2**256),
        [
            TransactionException.GASPRICE_OVERFLOW,
            TransactionException.TYPE_6_FIELD_WIDTH_EXCEEDED,
        ],
        id="max_fee_overflow",
        marks=pytest.mark.exception_test,
    ),
    pytest.param(
        # Only the `max_fee` budget caps the tip, so no tip per gas that
        # fits 128 bits is too high for it.
        dict(max_priority_fee_per_gas=2**128 - 1),
        None,
        id="priority_fee_at_max",
    ),
    pytest.param(
        dict(max_priority_fee_per_gas=2**128),
        TransactionException.PRIORITY_OVERFLOW,
        id="priority_fee_above_128_bits",
        marks=pytest.mark.exception_test,
    ),
    pytest.param(
        dict(max_priority_fee_per_gas=2**256),
        [
            TransactionException.PRIORITY_OVERFLOW,
            TransactionException.TYPE_6_FIELD_WIDTH_EXCEEDED,
        ],
        id="priority_fee_overflow",
        marks=pytest.mark.exception_test,
    ),
    pytest.param(
        dict(frames=[], prove_sender=False),
        TransactionException.TYPE_6_INVALID_FRAME_FORMAT,
        id="no_frames",
        marks=pytest.mark.exception_test,
    ),
    pytest.param(
        dict(
            # The sender's proof frame leads the frames.
            frames=[Frame.verify()]
            + [Frame.default() for _ in range(Spec.MAX_FRAMES - 1)]
        ),
        TransactionException.TYPE_6_INVALID_FRAME_FORMAT,
        id="frame_count_above_max",
        marks=pytest.mark.exception_test,
    ),
    pytest.param(
        dict(
            frames=[Frame.verify()]
            + [Frame.default() for _ in range(Spec.MAX_FRAMES - 2)]
        ),
        None,
        id="frame_count_at_max",
    ),
    pytest.param(
        dict(blob_versioned_hashes=[blob_hash(version=2)]),
        TransactionException.TYPE_3_TX_INVALID_BLOB_VERSIONED_HASH,
        id="invalid_blob_hash_version",
        marks=pytest.mark.exception_test,
    ),
    pytest.param(
        dict(
            blob_versioned_hashes=lambda fork: [
                blob_hash(version=1, index=i)
                for i in range(fork.max_blobs_per_tx() + 1)
            ],
        ),
        TransactionException.TYPE_3_TX_BLOB_COUNT_EXCEEDED,
        id="blob_count_above_max",
        marks=pytest.mark.exception_test,
    ),
]
"""
Field-level variations of a minimal frame transaction, each with the
exception it must be rejected with, or `None` where the variation
sits exactly on the boundary of the rule and stays valid.
"""


@pytest.mark.parametrize("tx_overrides,error", TX_FIELD_CASES)
def test_invalid_tx_fields(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    tx_overrides: Dict[str, Any],
    error: TransactionException | List[TransactionException] | None,
) -> None:
    """
    Vary one transaction-level field of a minimal frame transaction and
    check that the transaction is rejected, or accepted at the exact
    boundary of the violated rule.

    Override values that depend on the fork are expressed as callables
    taking the fork, since the parametrize table is built before the
    fork is known.
    """
    # An overridden nonce is the sender's nonce too, so a case about
    # the nonce's bound is not also a nonce mismatch.
    nonce = tx_overrides.get("nonce", 0)
    sender = pre.fund_eoa(
        **({"nonce": nonce} if "nonce" in tx_overrides else {})
    )
    tx_kwargs: Dict[str, Any] = dict(
        sender=sender,
        frames=[Frame.verify()],
        error=error,
    )
    tx_kwargs.update(
        {
            key: value(fork) if callable(value) else value
            for key, value in tx_overrides.items()
        }
    )
    tx = Transaction(**tx_kwargs)

    state_test(
        pre=pre,
        tx=tx,
        # The sender's nonce only increments if the transaction is
        # valid and executes.
        post={sender: Account(nonce=nonce if error else nonce + 1)},
    )


@pytest.mark.parametrize("tx_overrides,error", TX_FIELD_CASES)
def test_invalid_tx_fields_transaction(
    transaction_test: TransactionTestFiller,
    pre: Alloc,
    fork: Fork,
    tx_overrides: Dict[str, Any],
    error: TransactionException | List[TransactionException] | None,
) -> None:
    """
    Assert the same field-level rules as `test_invalid_tx_fields` on
    the transaction itself rather than on a block containing it; see
    the module docstring for why every static case fills both formats.
    """
    tx_kwargs: Dict[str, Any] = dict(
        sender=pre.fund_eoa(),
        frames=[Frame.verify()],
        error=error,
    )
    tx_kwargs.update(
        {
            key: value(fork) if callable(value) else value
            for key, value in tx_overrides.items()
        }
    )

    transaction_test(pre=pre, tx=Transaction(**tx_kwargs))


ZERO_ADDRESS = Address(0)
"""A sender the static rules accept: they only check its length."""


# Placing code at a fixed address mutates the shared pre-alloc.
@pytest.mark.pre_alloc_mutable
def test_zero_address_sender(
    state_test: StateTestFiller,
    pre: Alloc,
) -> None:
    """
    Accept a frame transaction sent from the zero address, whose code
    approves execution and payment.
    """
    pre[ZERO_ADDRESS] = Account(
        code=Op.APPROVE(0, 0, Spec.APPROVE_EXECUTION_AND_PAYMENT),
        balance=10**18,
    )
    tx = Transaction(sender=ZERO_ADDRESS, frames=[Frame.verify()])

    state_test(pre=pre, tx=tx, post={ZERO_ADDRESS: Account(nonce=1)})


def test_zero_address_sender_transaction(
    transaction_test: TransactionTestFiller,
    pre: Alloc,
) -> None:
    """
    Accept the zero-address sender of `test_zero_address_sender` on the
    transaction itself.
    """
    tx = Transaction(sender=ZERO_ADDRESS, frames=[Frame.verify()])

    transaction_test(pre=pre, tx=tx)


FOREIGN_TARGET = Address(0x1234)
"""An address that is never the transaction sender."""


FRAME_CASES = [
    pytest.param(
        [Frame.verify(), Frame.default(value=1)],
        TransactionException.TYPE_6_INVALID_FRAME_FORMAT,
        id="default_frame_with_value",
        marks=pytest.mark.exception_test,
    ),
    pytest.param(
        [Frame.verify(value=1)],
        TransactionException.TYPE_6_INVALID_FRAME_FORMAT,
        id="verify_frame_with_value",
        marks=pytest.mark.exception_test,
    ),
    pytest.param(
        # A frame targets the sender unless the test names another target,
        # so the value is transferred to itself.
        [Frame.verify(), Frame.sender(value=1)],
        None,
        id="sender_frame_with_value",
    ),
    pytest.param(
        [
            Frame.verify(flags=Spec.APPROVE_EXECUTION, target=FOREIGN_TARGET),
        ],
        TransactionException.TYPE_6_INVALID_FRAME_FORMAT,
        id="approve_execution_frame_with_foreign_target",
        marks=pytest.mark.exception_test,
    ),
    pytest.param(
        # An empty target does not stand for the sender.
        [Frame.verify(target=None)],
        TransactionException.TYPE_6_INVALID_FRAME_FORMAT,
        id="verify_frame_with_empty_target",
        marks=pytest.mark.exception_test,
    ),
    pytest.param(
        [Frame.verify(), Frame.sender(target=None)],
        TransactionException.TYPE_6_INVALID_FRAME_FORMAT,
        id="sender_frame_with_empty_target",
        marks=pytest.mark.exception_test,
    ),
    pytest.param(
        [Frame.verify(), Frame.default(target=None)],
        TransactionException.TYPE_6_INVALID_FRAME_FORMAT,
        id="default_frame_with_empty_target",
        marks=pytest.mark.exception_test,
    ),
    pytest.param(
        # The zero address is a target like any other.
        [Frame.verify(), Frame.default(target=Address(0))],
        None,
        id="default_frame_with_zero_address_target",
    ),
    pytest.param(
        [
            Frame.verify(),
            Frame.verify(flags=Spec.ATOMIC_BATCH_FLAG),
            Frame.default(),
        ],
        TransactionException.TYPE_6_INVALID_FRAME_FORMAT,
        id="atomic_flag_on_verify_frame",
        marks=pytest.mark.exception_test,
    ),
    pytest.param(
        [
            Frame.verify(),
            Frame.default(flags=Spec.ATOMIC_BATCH_FLAG),
        ],
        TransactionException.TYPE_6_INVALID_FRAME_FORMAT,
        id="atomic_flag_on_last_frame",
        marks=pytest.mark.exception_test,
    ),
    pytest.param(
        [
            Frame.verify(),
            Frame.default(flags=Spec.ATOMIC_BATCH_FLAG),
            Frame.verify(flags=Spec.APPROVE_NONE),
        ],
        TransactionException.TYPE_6_INVALID_FRAME_FORMAT,
        id="atomic_batch_followed_by_verify_frame",
        marks=pytest.mark.exception_test,
    ),
    pytest.param(
        # Identical to `atomic_flag_on_last_frame` except for the
        # trailing batch terminator, which makes the batch valid.
        [
            Frame.verify(),
            Frame.default(flags=Spec.ATOMIC_BATCH_FLAG),
            Frame.default(),
        ],
        None,
        id="atomic_batch_of_default_frames",
    ),
    pytest.param(
        # Approval scope is disallowed on every frame of a batch. This is
        # the flagged member; `atomic_batch_of_default_frames` above is the
        # same shape without the scope, and is valid.
        [
            Frame.verify(),
            Frame.default(flags=Spec.ATOMIC_BATCH_FLAG | Spec.APPROVE_PAYMENT),
            Frame.default(),
        ],
        TransactionException.TYPE_6_INVALID_FRAME_FORMAT,
        id="approval_scope_on_flagged_batch_frame",
        marks=pytest.mark.exception_test,
    ),
    pytest.param(
        # The terminating frame carries no flag of its own but still
        # belongs to the batch, so the same rule applies to it. Without
        # this case an implementation that only checks flagged frames
        # passes, and the approval context is no longer constant across
        # the batch.
        [
            Frame.verify(),
            Frame.default(flags=Spec.ATOMIC_BATCH_FLAG),
            Frame.default(flags=Spec.APPROVE_PAYMENT),
        ],
        TransactionException.TYPE_6_INVALID_FRAME_FORMAT,
        id="approval_scope_on_batch_terminating_frame",
        marks=pytest.mark.exception_test,
    ),
    pytest.param(
        # A frame after the batch has ended is unaffected: the terminator
        # closed the batch, so this frame is outside it. Pins the rule's
        # upper boundary, so an implementation cannot satisfy the two cases
        # above by rejecting approval scope on any frame following a batch.
        [
            Frame.verify(),
            Frame.default(flags=Spec.ATOMIC_BATCH_FLAG),
            Frame.default(),
            Frame.default(flags=Spec.APPROVE_PAYMENT),
        ],
        None,
        id="approval_scope_after_batch_terminator",
    ),
    pytest.param(
        # Each frame's gas limit fits into 64 bits, but their total does
        # not, so a client summing in 64 bits must not wrap it below the
        # EIP-7825 cap. The budgets also exceed the block's gas capacity,
        # but that check depends on the block, so it follows static
        # validity.
        [
            Frame.verify(),
            Frame.default(gas_limit=2**64 - 1),
        ],
        TransactionException.GAS_LIMIT_EXCEEDS_MAXIMUM,
        id="frame_gas_sum_overflows",
        marks=[
            pytest.mark.exception_test,
            pytest.mark.execute(
                pytest.mark.skip(
                    reason="declared frame budgets near 2**64 require a "
                    "max_fee far beyond what execute mode can fund"
                )
            ),
        ],
    ),
    pytest.param(
        # As above with a state budget, whose total the EIP-8037 cap
        # bounds instead. The budgets also exceed the block's gas
        # capacity, but that check depends on the block, so it follows
        # static validity.
        [
            Frame.verify(),
            Frame.default(state_gas_limit=2**64 - 1),
        ],
        TransactionException.GAS_LIMIT_EXCEEDS_MAXIMUM,
        id="frame_state_gas_sum_overflows",
        marks=[
            pytest.mark.exception_test,
            pytest.mark.execute(
                pytest.mark.skip(
                    reason="declared frame budgets near 2**64 require a "
                    "max_fee far beyond what execute mode can fund"
                )
            ),
        ],
    ),
    pytest.param(
        # Each dimension's budget fits into 64 bits on its own; only
        # their cross-dimension sum overflows. The execution total alone
        # exceeds the EIP-7825 cap. The budgets also exceed the block's
        # gas capacity, but that check depends on the block, so it
        # follows static validity.
        [
            Frame.verify(),
            Frame.default(gas_limit=2**63, state_gas_limit=2**63),
        ],
        TransactionException.GAS_LIMIT_EXCEEDS_MAXIMUM,
        id="frame_gas_cross_dimension_sum_overflows",
        marks=[
            pytest.mark.exception_test,
            pytest.mark.execute(
                pytest.mark.skip(
                    reason="declared frame budgets near 2**64 require a "
                    "max_fee far beyond what execute mode can fund"
                )
            ),
        ],
    ),
    pytest.param(
        # As above, but the execution total stays within the EIP-7825
        # cap, which state gas is exempt from. The running total across
        # both frames reaches exactly 2**64, which a client summing in 64
        # bits wraps to zero, below the EIP-8037 cap the total breaks.
        # The budgets also exceed the block's gas capacity, but that check
        # depends on the block, so it follows static validity.
        [
            Frame.verify(gas_limit=2**20, state_gas_limit=0),
            Frame.default(gas_limit=0, state_gas_limit=2**64 - 2**20),
        ],
        TransactionException.GAS_LIMIT_EXCEEDS_MAXIMUM,
        id="frame_gas_cross_dimension_sum_overflows_within_gas_cap",
        marks=[
            pytest.mark.exception_test,
            pytest.mark.execute(
                pytest.mark.skip(
                    reason="declared frame budgets near 2**64 require a "
                    "max_fee far beyond what execute mode can fund"
                )
            ),
        ],
    ),
    # Decode-time rejections: field values outside their type's
    # domain never construct, so the transaction never decodes.
    pytest.param(
        [Frame.verify(), Frame(mode=Spec.UNDEFINED_MODE)],
        TransactionException.TYPE_6_INVALID_FRAME_FORMAT,
        id="undefined_frame_mode",
        marks=pytest.mark.exception_test,
    ),
    pytest.param(
        [Frame.verify(), Frame(mode=255)],
        TransactionException.TYPE_6_INVALID_FRAME_FORMAT,
        id="undefined_frame_mode_high",
        marks=pytest.mark.exception_test,
    ),
    pytest.param(
        [Frame.verify(), Frame.default(flags=0x20)],
        TransactionException.TYPE_6_INVALID_FRAME_FORMAT,
        id="reserved_frame_flag",
        marks=pytest.mark.exception_test,
    ),
    pytest.param(
        [Frame.verify(), Frame.default(flags=0xFF)],
        TransactionException.TYPE_6_INVALID_FRAME_FORMAT,
        id="reserved_frame_flag_high",
        marks=pytest.mark.exception_test,
    ),
    pytest.param(
        # Only the reserved bits, so the approval and atomic batch bits
        # break no other rule.
        [Frame.verify(), Frame.default(flags=0xF8)],
        TransactionException.TYPE_6_INVALID_FRAME_FORMAT,
        id="reserved_frame_flags_only",
        marks=pytest.mark.exception_test,
    ),
    pytest.param(
        # Only the lowest reserved bit, next to the atomic batch bit.
        [Frame.verify(), Frame.default(flags=Spec.RESERVED_FLAG)],
        TransactionException.TYPE_6_INVALID_FRAME_FORMAT,
        id="reserved_frame_flag_bit_3",
        marks=pytest.mark.exception_test,
    ),
    pytest.param(
        [
            Frame.verify(
                flags=Spec.APPROVE_EXECUTION_AND_PAYMENT | Spec.RESERVED_FLAG
            )
        ],
        TransactionException.TYPE_6_INVALID_FRAME_FORMAT,
        id="reserved_frame_flag_bit_3_on_verify_frame",
        marks=pytest.mark.exception_test,
    ),
    pytest.param(
        [Frame.verify(), Frame.sender(flags=Spec.RESERVED_FLAG)],
        TransactionException.TYPE_6_INVALID_FRAME_FORMAT,
        id="reserved_frame_flag_bit_3_on_sender_frame",
        marks=pytest.mark.exception_test,
    ),
    pytest.param(
        [
            Frame.verify(),
            Frame.default(flags=Spec.ATOMIC_BATCH_FLAG | Spec.RESERVED_FLAG),
            Frame.default(),
        ],
        TransactionException.TYPE_6_INVALID_FRAME_FORMAT,
        id="reserved_frame_flag_bit_3_on_atomic_batch_frame",
        marks=pytest.mark.exception_test,
    ),
    pytest.param(
        # Only the highest bit, which stays reserved should lower bits
        # gain a meaning.
        [Frame.verify(), Frame.default(flags=0x80)],
        TransactionException.TYPE_6_INVALID_FRAME_FORMAT,
        id="reserved_frame_flag_top_bit",
        marks=pytest.mark.exception_test,
    ),
    pytest.param(
        # A client that decodes the gas limits to 64 bits cannot decode
        # this one, nor read a block body holding it. A client that
        # decodes to a wider type rejects it by the EIP-7825 cap
        # instead.
        [Frame.verify(), Frame.default(gas_limit=2**64)],
        [
            TransactionException.TYPE_6_INVALID_FRAME_FORMAT,
            TransactionException.TYPE_6_FIELD_WIDTH_EXCEEDED,
            TransactionException.GAS_LIMIT_EXCEEDS_MAXIMUM,
        ],
        id="frame_gas_above_64_bits",
        marks=[
            pytest.mark.exception_test,
            pytest.mark.execute(
                pytest.mark.skip(
                    reason="declared frame budgets near 2**64 require a "
                    "max_fee far beyond what execute mode can fund"
                )
            ),
        ],
    ),
    pytest.param(
        # As above: too wide to decode to 64 bits, and over the EIP-8037
        # cap for a client that decodes to a wider type.
        [Frame.verify(), Frame.default(state_gas_limit=2**64)],
        [
            TransactionException.TYPE_6_INVALID_FRAME_FORMAT,
            TransactionException.TYPE_6_FIELD_WIDTH_EXCEEDED,
            TransactionException.GAS_LIMIT_EXCEEDS_MAXIMUM,
        ],
        id="frame_state_gas_above_64_bits",
        marks=[
            pytest.mark.exception_test,
            pytest.mark.execute(
                pytest.mark.skip(
                    reason="declared frame budgets near 2**64 require a "
                    "max_fee far beyond what execute mode can fund"
                )
            ),
        ],
    ),
]
"""
Frame-list variations of a minimal frame transaction, each with the
exception it must be rejected with, or `None` where the variation is
the nearest-valid counterpart of a rejected case.
"""


def covering_max_fee(
    fork: Fork, sender: EOA | Address, frames: List[Frame]
) -> int:
    """
    Return the default `max_fee`, raised to the fee the frames' declared
    budgets require, so the fee budget check never adds a second reason
    to reject a case.
    """
    return max(
        TransactionDefaults.max_fee,
        fee_budget(fork, sender, frames).required_max_fee,
    )


@pytest.mark.parametrize("frames,error", FRAME_CASES)
def test_frame_constraints(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    frames: Union[List[Frame], Callable[[Alloc, Address], List[Frame]]],
    error: TransactionException | List[TransactionException] | None,
) -> None:
    """
    Vary the frame list of a minimal frame transaction and check that
    per-frame static constraints reject the transaction, or accept the
    nearest-valid variant.

    Frame lists that depend on the pre-state or the sender are
    expressed as callables taking both, since the parametrize table is
    built before either is known.
    """
    sender = pre.fund_eoa()
    frame_list = frames(pre, sender) if callable(frames) else frames
    tx = Transaction(
        sender=sender,
        frames=frame_list,
        max_fee=covering_max_fee(fork, sender, frame_list),
        error=error,
    )

    state_test(
        pre=pre,
        tx=tx,
        # The sender's nonce only increments if the transaction is
        # valid and executes.
        post={sender: Account(nonce=0 if error else 1)},
    )


@pytest.mark.parametrize("frames,error", FRAME_CASES)
def test_frame_constraints_transaction(
    transaction_test: TransactionTestFiller,
    pre: Alloc,
    fork: Fork,
    frames: Union[List[Frame], Callable[[Alloc, Address], List[Frame]]],
    error: TransactionException | List[TransactionException] | None,
) -> None:
    """
    Assert the same per-frame rules as `test_frame_constraints` on the
    transaction itself rather than on a block containing it; see the
    module docstring for why every static case fills both formats.
    """
    sender = pre.fund_eoa()
    frame_list = frames(pre, sender) if callable(frames) else frames
    tx = Transaction(
        sender=sender,
        frames=frame_list,
        max_fee=covering_max_fee(fork, sender, frame_list),
        error=error,
    )

    transaction_test(pre=pre, tx=tx)


EXPIRY_VERIFIER_CASES = [
    pytest.param(
        [Frame.verify(), Frame.expiry(data=b"")],
        TransactionException.TYPE_6_INVALID_FRAME_FORMAT,
        id="expiry_data_empty",
        marks=pytest.mark.exception_test,
    ),
    pytest.param(
        [Frame.verify(), Frame.expiry(data=b"\xff" * 7)],
        TransactionException.TYPE_6_INVALID_FRAME_FORMAT,
        id="expiry_data_too_short",
        marks=pytest.mark.exception_test,
    ),
    pytest.param(
        [Frame.verify(), Frame.expiry(data=b"\xff" * 9)],
        TransactionException.TYPE_6_INVALID_FRAME_FORMAT,
        id="expiry_data_too_long",
        marks=pytest.mark.exception_test,
    ),
    pytest.param(
        [Frame.verify(), Frame.expiry(flags=Spec.APPROVE_PAYMENT)],
        TransactionException.TYPE_6_INVALID_FRAME_FORMAT,
        id="expiry_frame_with_flags",
        marks=pytest.mark.exception_test,
    ),
    pytest.param(
        # Execution approval must also target the sender, so the target
        # rule rejects this case too; `expiry_frame_with_flags` is the
        # case that isolates the expiry verifier's flags rule.
        [Frame.verify(), Frame.expiry(flags=Spec.APPROVE_EXECUTION)],
        TransactionException.TYPE_6_INVALID_FRAME_FORMAT,
        id="expiry_frame_with_execution_flag",
        marks=pytest.mark.exception_test,
    ),
    pytest.param(
        # As above, the target rule rejects this case too.
        [
            Frame.verify(),
            Frame.expiry(flags=Spec.APPROVE_EXECUTION_AND_PAYMENT),
        ],
        TransactionException.TYPE_6_INVALID_FRAME_FORMAT,
        id="expiry_frame_with_execution_and_payment_flags",
        marks=pytest.mark.exception_test,
    ),
    pytest.param(
        # The expiry verifier creates no state, so its frame must
        # declare no state gas budget.
        [Frame.verify(), Frame.expiry(state_gas_limit=1)],
        TransactionException.TYPE_6_INVALID_FRAME_FORMAT,
        id="expiry_frame_with_state_gas",
        marks=pytest.mark.exception_test,
    ),
    pytest.param(
        # Each frame on its own is well-formed; only their
        # multiplicity violates the rule.
        [Frame.verify(), Frame.expiry(), Frame.expiry()],
        TransactionException.TYPE_6_INVALID_FRAME_FORMAT,
        id="multiple_expiry_frames",
        marks=pytest.mark.exception_test,
    ),
    pytest.param(
        # The expiry shape rules apply only to `VERIFY` frames, so
        # a `DEFAULT` frame targeting the predeploy may carry data
        # of any length. Its execution reverts, but a failing
        # non-`VERIFY` frame does not invalidate the transaction.
        [
            Frame.verify(),
            Frame.default(target=Spec.EXPIRY_VERIFIER, data=b"\xff" * 7),
        ],
        None,
        id="default_frame_targeting_expiry_verifier",
    ),
    pytest.param(
        # The expiry shape rules key on the predeploy's address, so
        # a `VERIFY` frame elsewhere may carry data of any length.
        # The target must hold code that succeeds, since the
        # default verify code fails frames with no approval scope.
        lambda pre, _sender: [
            Frame.verify(),
            Frame.verify(
                flags=Spec.APPROVE_NONE,
                target=pre.deploy_contract(code=Op.STOP),
                data=b"\xff" * 7,
            ),
        ],
        None,
        id="verify_frame_with_expiry_data_to_other_target",
    ),
]
"""
Shape variations of an expiry verifier frame — a `VERIFY` frame
targeting the expiry verifier predeploy — each with the exception it
must be rejected with, or `None` where the variation is the
nearest-valid counterpart of a rejected case.
"""


@pytest.mark.parametrize("frames,error", EXPIRY_VERIFIER_CASES)
def test_expiry_verifier_constraints(
    state_test: StateTestFiller,
    pre: Alloc,
    frames: Union[List[Frame], Callable[[Alloc, Address], List[Frame]]],
    error: Optional[TransactionException],
) -> None:
    """
    Vary the shape of an expiry verifier frame — a `VERIFY` frame
    targeting the expiry verifier predeploy — and check that its
    static constraints reject the transaction, or accept the
    nearest-valid variant.
    """
    sender = pre.fund_eoa()
    tx = Transaction(
        sender=sender,
        frames=frames(pre, sender) if callable(frames) else frames,
        error=error,
    )

    state_test(
        pre=pre,
        tx=tx,
        # The sender's nonce only increments if the transaction is
        # valid and executes.
        post={sender: Account(nonce=0 if error else 1)},
    )


@pytest.mark.parametrize("frames,error", EXPIRY_VERIFIER_CASES)
def test_expiry_verifier_constraints_transaction(
    transaction_test: TransactionTestFiller,
    pre: Alloc,
    frames: Union[List[Frame], Callable[[Alloc, Address], List[Frame]]],
    error: Optional[TransactionException],
) -> None:
    """
    Assert the same expiry verifier frame rules as
    `test_expiry_verifier_constraints` on the transaction itself rather
    than on a block containing it; see the module docstring for why
    every static case fills both formats.
    """
    sender = pre.fund_eoa()
    tx = Transaction(
        sender=sender,
        frames=frames(pre, sender) if callable(frames) else frames,
        error=error,
    )

    transaction_test(pre=pre, tx=tx)


# The gas boundary tests use a contract sender: contract senders carry
# no proof frames, so the transaction's intrinsic cost reduces to
# the base and per-frame constants plus its data tokens, keeping the
# boundary arithmetic exact and content-independent.


FRAME_GAS_CAP_CASES = [
    pytest.param(0, None, id="at_cap"),
    pytest.param(
        1,
        TransactionException.GAS_LIMIT_EXCEEDS_MAXIMUM,
        id="above_cap",
        marks=pytest.mark.exception_test,
    ),
]
"""
Gas in excess of the per-transaction cap, driven by a frame's gas
limit, with the exception the excess must be rejected with.
"""


@pytest.mark.parametrize("cap_excess,error", FRAME_GAS_CAP_CASES)
def test_gas_limit_cap_from_frame_gas(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    cap_excess: int,
    error: Optional[TransactionException],
) -> None:
    """
    Size a frame's gas limit so the transaction's derived gas limit —
    intrinsic cost plus the frame gas — lands exactly on the
    per-transaction gas cap, or one above it.
    """
    sender = pre.deploy_contract(
        code=Op.APPROVE(0, 0, Spec.APPROVE_EXECUTION_AND_PAYMENT),
        balance=10**18,
    )
    # A contract sender carries no proof frames and the frame no data,
    # so a frame count prices the intrinsic cost exactly.
    intrinsic = fork.frame_transaction_intrinsic_cost_calculator()(
        frames=1,
        return_cost_deducted_prior_execution=True,
    )
    cap = fork.transaction_gas_limit_cap()
    assert cap is not None

    tx = Transaction(
        sender=sender,
        nonce=1,
        frames=[Frame.verify(gas_limit=cap - intrinsic + cap_excess)],
        error=error,
    )

    state_test(
        pre=pre,
        tx=tx,
        post={sender: Account(nonce=1 if error else 2)},
    )


@pytest.mark.parametrize("cap_excess,error", FRAME_GAS_CAP_CASES)
def test_gas_limit_cap_from_frame_gas_transaction(
    transaction_test: TransactionTestFiller,
    pre: Alloc,
    fork: Fork,
    cap_excess: int,
    error: Optional[TransactionException],
) -> None:
    """
    Assert the same gas cap rule as `test_gas_limit_cap_from_frame_gas`
    on the transaction itself rather than on a block containing it; see
    the module docstring for why every static case fills both formats.
    """
    sender = pre.deploy_contract(
        code=Op.APPROVE(0, 0, Spec.APPROVE_EXECUTION_AND_PAYMENT),
        balance=10**18,
    )
    intrinsic = fork.frame_transaction_intrinsic_cost_calculator()(
        frames=1,
        return_cost_deducted_prior_execution=True,
    )
    cap = fork.transaction_gas_limit_cap()
    assert cap is not None

    tx = Transaction(
        sender=sender,
        nonce=1,
        frames=[Frame.verify(gas_limit=cap - intrinsic + cap_excess)],
        error=error,
    )

    transaction_test(pre=pre, tx=tx)


def test_gas_limit_cap_exempts_state_gas(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
) -> None:
    """
    Declare a state gas budget as large as the per-transaction gas cap
    on a transaction whose execution dimension sits exactly at the cap.

    The cap of EIP-7825 binds the execution dimension alone, so the
    state budget does not count toward it and the transaction stays
    valid.
    """
    sender = pre.deploy_contract(
        code=Op.APPROVE(0, 0, Spec.APPROVE_EXECUTION_AND_PAYMENT),
        balance=10**18,
    )
    intrinsic = fork.frame_transaction_intrinsic_cost_calculator()(
        frames=1,
        return_cost_deducted_prior_execution=True,
    )
    cap = fork.transaction_gas_limit_cap()
    assert cap is not None

    tx = Transaction(
        sender=sender,
        nonce=1,
        frames=[Frame.verify(gas_limit=cap - intrinsic, state_gas_limit=cap)],
    )

    state_test(
        pre=pre,
        tx=tx,
        post={sender: Account(nonce=2)},
    )


def test_gas_limit_cap_exempts_state_gas_transaction(
    transaction_test: TransactionTestFiller,
    pre: Alloc,
    fork: Fork,
) -> None:
    """
    Assert the same state gas exemption as
    `test_gas_limit_cap_exempts_state_gas` on the transaction itself
    rather than on a block containing it; see the module docstring for
    why every static case fills both formats.
    """
    sender = pre.deploy_contract(
        code=Op.APPROVE(0, 0, Spec.APPROVE_EXECUTION_AND_PAYMENT),
        balance=10**18,
    )
    intrinsic = fork.frame_transaction_intrinsic_cost_calculator()(
        frames=1,
        return_cost_deducted_prior_execution=True,
    )
    cap = fork.transaction_gas_limit_cap()
    assert cap is not None

    tx = Transaction(
        sender=sender,
        nonce=1,
        frames=[Frame.verify(gas_limit=cap - intrinsic, state_gas_limit=cap)],
    )

    transaction_test(pre=pre, tx=tx)


def total_gas_cap_frames(
    fork: Fork, anchor: str, cap_excess: int
) -> List[Frame]:
    """
    Return frames whose state budget lifts the transaction's total gas
    limit exactly onto the EIP-8037 cap, or `cap_excess` past it, with
    the execution dimension set by the standard side or by a binding
    calldata floor.
    """
    total_cap = fork.transaction_total_gas_limit_cap()
    assert total_cap is not None
    intrinsic = fork.frame_transaction_intrinsic_cost_calculator()
    floor = fork.frame_transaction_data_floor_cost_calculator()

    def frames(state_gas_limit: int) -> List[Frame]:
        frames = [Frame.verify(state_gas_limit=state_gas_limit)]
        if anchor == "calldata_floor":
            frames.append(Frame.default(gas_limit=0, data=bytes(10_000)))
        return frames

    # A placeholder budget as wide when encoded as the final one, so the
    # floor, which prices the encoding, stays the same.
    placeholder = 2**31
    sized = frames(placeholder)
    # The premise of each anchor: whether the floor binds.
    standard = intrinsic(
        frames=sized, return_cost_deducted_prior_execution=True
    ) + sum(int(frame.gas_limit) for frame in sized)
    assert (floor(frames=sized) > standard) == (anchor == "calldata_floor")
    # The state budget adds to the total gas limit as it is.
    state_gas_limit = (
        total_cap - (intrinsic(frames=sized) - placeholder) + cap_excess
    )
    capped = frames(state_gas_limit)
    assert intrinsic(frames=capped) == total_cap + cap_excess
    return capped


TOTAL_GAS_CAP_CASES = [
    pytest.param(anchor, cap_excess, error, id=f"{anchor}_{case}", marks=marks)
    for anchor in ("standard", "calldata_floor")
    for cap_excess, error, case, marks in (
        (0, None, "at_cap", ()),
        (
            1,
            TransactionException.GAS_LIMIT_EXCEEDS_MAXIMUM,
            "above_cap",
            pytest.mark.exception_test,
        ),
    )
]
"""
The side setting the execution dimension, the gas in excess of the
EIP-8037 cap that the state budget adds to it, and the exception the
excess must be rejected with.
"""


@pytest.mark.execute(
    pytest.mark.skip(
        reason="Requires block gas limit above TX_MAX_TOTAL_GAS_LIMIT"
    )
)
@pytest.mark.parametrize("anchor,cap_excess,error", TOTAL_GAS_CAP_CASES)
def test_total_gas_limit_cap_from_state_gas(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    anchor: str,
    cap_excess: int,
    error: Optional[TransactionException],
) -> None:
    """
    Size a state gas budget so the transaction's total gas limit, its
    execution dimension plus its state budgets, lands exactly on the
    EIP-8037 cap, or one above it, while the execution dimension stays
    within the EIP-7825 cap.
    """
    total_cap = fork.transaction_total_gas_limit_cap()
    assert total_cap is not None
    sender = pre.deploy_contract(
        code=Op.APPROVE(0, 0, Spec.APPROVE_EXECUTION_AND_PAYMENT),
        balance=10**18,
    )
    frames = total_gas_cap_frames(fork, anchor, cap_excess)
    tx = Transaction(
        sender=sender,
        nonce=1,
        frames=frames,
        max_fee=covering_max_fee(fork, sender, frames),
        error=error,
    )

    state_test(
        # The block has room for the above-cap transaction, so only the
        # cap rejects it.
        env=Environment(gas_limit=2 * total_cap),
        pre=pre,
        tx=tx,
        post={sender: Account(nonce=1 if error else 2)},
    )


@pytest.mark.execute(
    pytest.mark.skip(
        reason="Requires block gas limit above TX_MAX_TOTAL_GAS_LIMIT"
    )
)
@pytest.mark.parametrize("anchor,cap_excess,error", TOTAL_GAS_CAP_CASES)
def test_total_gas_limit_cap_from_state_gas_transaction(
    transaction_test: TransactionTestFiller,
    pre: Alloc,
    fork: Fork,
    anchor: str,
    cap_excess: int,
    error: Optional[TransactionException],
) -> None:
    """
    Assert the same total gas cap rule as
    `test_total_gas_limit_cap_from_state_gas` on the transaction itself
    rather than on a block containing it; see the module docstring for
    why every static case fills both formats.
    """
    sender = pre.deploy_contract(
        code=Op.APPROVE(0, 0, Spec.APPROVE_EXECUTION_AND_PAYMENT),
        balance=10**18,
    )
    frames = total_gas_cap_frames(fork, anchor, cap_excess)
    tx = Transaction(
        sender=sender,
        nonce=1,
        frames=frames,
        max_fee=covering_max_fee(fork, sender, frames),
        error=error,
    )

    transaction_test(pre=pre, tx=tx)


def calldata_floor_cap_frames(fork: Fork, cap_excess: int) -> List[Frame]:
    """
    Return frames whose calldata floor is the largest that fits under
    the per-transaction gas cap, or with `cap_excess` the smallest that
    exceeds it. The floor prices every encoded frame byte, so the data
    length is searched against the floor of the frames themselves.
    """
    cap = fork.transaction_gas_limit_cap()
    assert cap is not None
    floor = fork.frame_transaction_data_floor_cost_calculator()

    def frames(data_length: int) -> List[Frame]:
        return [
            Frame.verify(),
            Frame.default(gas_limit=0, data=bytes(data_length)),
        ]

    first_above_cap = floor_binding_padding(
        lambda data_length: floor(frames=frames(data_length)) > cap,
        upper_bound=cap,
    )
    cap_frames = frames(first_above_cap - 1 + cap_excess)
    # The premise of both cases: only the floor reaches the cap.
    standard = fork.frame_transaction_intrinsic_cost_calculator()(
        frames=cap_frames, return_cost_deducted_prior_execution=True
    ) + sum(int(frame.gas_limit) for frame in cap_frames)
    assert standard < cap
    return cap_frames


CALLDATA_FLOOR_CAP_CASES = [
    pytest.param(0, None, id="below_cap"),
    pytest.param(
        1,
        TransactionException.GAS_LIMIT_EXCEEDS_MAXIMUM,
        id="above_cap",
        marks=pytest.mark.exception_test,
    ),
]
"""
Gas in excess of the per-transaction cap, driven by the calldata
floor, with the exception the excess must be rejected with.
"""


@pytest.mark.parametrize("cap_excess,error", CALLDATA_FLOOR_CAP_CASES)
def test_gas_limit_cap_from_calldata_floor(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    cap_excess: int,
    error: Optional[TransactionException],
) -> None:
    """
    Drive the calldata floor across the per-transaction gas cap with
    zero-byte frame data while the standard gas limit stays far below
    it, pinning that the cap applies to the larger of the two anchors.
    """
    sender = pre.deploy_contract(
        code=Op.APPROVE(0, 0, Spec.APPROVE_EXECUTION_AND_PAYMENT),
        balance=10**18,
    )
    tx = Transaction(
        sender=sender,
        nonce=1,
        frames=calldata_floor_cap_frames(fork, cap_excess),
        error=error,
    )

    state_test(
        pre=pre,
        tx=tx,
        post={sender: Account(nonce=1 if error else 2)},
    )


@pytest.mark.parametrize("cap_excess,error", CALLDATA_FLOOR_CAP_CASES)
def test_gas_limit_cap_from_calldata_floor_transaction(
    transaction_test: TransactionTestFiller,
    pre: Alloc,
    fork: Fork,
    cap_excess: int,
    error: Optional[TransactionException],
) -> None:
    """
    Assert the same gas cap rule as
    `test_gas_limit_cap_from_calldata_floor` on the transaction itself
    rather than on a block containing it; see the module docstring for
    why every static case fills both formats.
    """
    sender = pre.deploy_contract(
        code=Op.APPROVE(0, 0, Spec.APPROVE_EXECUTION_AND_PAYMENT),
        balance=10**18,
    )
    tx = Transaction(
        sender=sender,
        nonce=1,
        frames=calldata_floor_cap_frames(fork, cap_excess),
        error=error,
    )

    transaction_test(pre=pre, tx=tx)


def rlp_header(length: int, offset: int) -> bytes:
    """Encode the RLP header of a payload of `length` bytes."""
    if length < 56:
        return bytes([offset + length])
    size = length.to_bytes((length.bit_length() + 7) // 8, "big")
    return bytes([offset + 55 + len(size)]) + size


def rlp_encode(item: Any) -> bytes:
    """Encode a nested list of byte strings and integers as RLP."""
    if isinstance(item, list):
        payload = b"".join(rlp_encode(element) for element in item)
        return rlp_header(len(payload), 0xC0) + payload
    if isinstance(item, bytes):
        data = bytes(item)
    else:
        value = int(item)
        data = value.to_bytes((value.bit_length() + 7) // 8, "big")
    if len(data) == 1 and data[0] < 0x80:
        return data
    return rlp_header(len(data), 0x80) + data


FRAME_ENCODING_CASES = [
    pytest.param(None, None, id="reencoded"),
    *(
        pytest.param(
            lambda frame, length=length: (
                frame[:2] + [bytes(length)] + frame[3:]
            ),
            TransactionException.TYPE_6_INVALID_FRAME_FORMAT,
            id=f"target_{length}_bytes",
            marks=pytest.mark.exception_test,
        )
        for length in (0, 19, 21, 32)
    ),
    pytest.param(
        lambda frame: frame[:5] + [[frame[5]]],
        TransactionException.TYPE_6_INVALID_FRAME_FORMAT,
        id="data_as_list",
        marks=pytest.mark.exception_test,
    ),
    pytest.param(
        lambda frame: frame[:3] + [frame[3][:1]] + frame[4:],
        TransactionException.TYPE_6_INVALID_FRAME_FORMAT,
        id="limits_one_item",
        marks=pytest.mark.exception_test,
    ),
    pytest.param(
        lambda frame: frame[:3] + [[*frame[3], 0]] + frame[4:],
        TransactionException.TYPE_6_INVALID_FRAME_FORMAT,
        id="limits_three_items",
        marks=pytest.mark.exception_test,
    ),
    pytest.param(
        lambda frame: frame[:3] + [frame[3][0]] + frame[4:],
        TransactionException.TYPE_6_INVALID_FRAME_FORMAT,
        id="limits_as_integer",
        marks=pytest.mark.exception_test,
    ),
    pytest.param(
        lambda frame: frame[:5],
        TransactionException.TYPE_6_INVALID_FRAME_FORMAT,
        id="five_items",
        marks=pytest.mark.exception_test,
    ),
    pytest.param(
        lambda frame: [*frame, b""],
        TransactionException.TYPE_6_INVALID_FRAME_FORMAT,
        id="seven_items",
        marks=pytest.mark.exception_test,
    ),
]
"""
Changes to the encoding of a frame, each against the frame's six items
with a 20-byte `target`, `limits` a two-item list and `data` a byte
string, and the valid transaction re-encoded unchanged.
"""


@pytest.mark.parametrize("change,error", FRAME_ENCODING_CASES)
def test_frame_encoding(
    transaction_test: TransactionTestFiller,
    pre: Alloc,
    fork: Fork,
    change: Optional[Callable[[List[Any]], List[Any]]],
    error: Optional[TransactionException],
) -> None:
    """
    Reject a transaction holding a frame encoded other than as its six
    items, with a 20-byte `target`, `limits` a two-item list and `data` a
    byte string.
    """
    tx = Transaction(
        sender=pre.fund_eoa(),
        frames=[Frame.verify(), Frame.default(data=b"\x01\x02")],
        error=error,
    )
    tx = tx.resolve_frames(fork).with_signature_and_sender()
    fields = tx.get_rlp_fields()
    items = tx.to_list(signing=False)
    frames = items[fields.index("frames")]
    if change is not None:
        frames[-1] = change(frames[-1])
    encoded = tx.get_rlp_prefix() + rlp_encode(items)
    if change is None:
        assert encoded == tx.rlp()
    tx.rlp_override = Bytes(encoded)

    transaction_test(pre=pre, tx=tx)
