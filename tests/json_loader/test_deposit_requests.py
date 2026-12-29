"""Check the deposit receipt transport for either contract variant."""

import pytest
from ethereum_types.bytes import Bytes32

from ethereum.exceptions import InvalidBlock
from ethereum.forks.bogota.blocks import Log
from ethereum.forks.bogota.deposits import collect_deposit_requests
from ethereum.forks.bogota.vm import BlockOutput
from ethereum.state import Address

DEPOSIT = Address(bytes.fromhex("00" * 18 + "8394"))
OTHER = Address(bytes(20))


def output_with_receipts(*receipts: tuple[Log, ...]) -> BlockOutput:
    """Return the logs that transaction processing adds to block output."""
    return BlockOutput(
        block_logs=tuple(log for receipt in receipts for log in receipt)
    )


def test_group_deposits_preserving_receipt_order() -> None:
    """Emit the validator batch before the builder batch."""
    builder = bytes([1]) * 68
    validator_one = bytes([2]) * 116
    validator_two = bytes([3]) * 116
    output = output_with_receipts(
        (Log(DEPOSIT, (), b"\x08" + builder),),
        (
            Log(DEPOSIT, (), b"\x07" + validator_one),
            Log(OTHER, (), b"\x07" + validator_two),
        ),
        (
            Log(DEPOSIT, (Bytes32(bytes(32)),), b"\x07" + validator_one),
            Log(DEPOSIT, (), b"\x07" + validator_two),
        ),
    )
    assert collect_deposit_requests(output, DEPOSIT) == [
        b"\x07" + validator_one + validator_two,
        b"\x08" + builder,
    ]
    builder_only = output_with_receipts((Log(DEPOSIT, (), b"\x08" + builder),))
    assert collect_deposit_requests(builder_only, DEPOSIT) == [
        b"\x08" + builder
    ]
    assert collect_deposit_requests(BlockOutput(), DEPOSIT) == []


@pytest.mark.parametrize(
    "data",
    [b"", b"\x09" + bytes(116), b"\x07" + bytes(115), b"\x08" + bytes(69)],
)
def test_reject_invalid_deposit_log(data: bytes) -> None:
    """Reject unknown tags and records with the wrong length."""
    output = output_with_receipts((Log(DEPOSIT, (), data),))
    with pytest.raises(InvalidBlock, match="deposit log"):
        collect_deposit_requests(output, DEPOSIT)


@pytest.mark.parametrize("tag", [b"\x07", b"\x08"])
def test_deposit_batch_limits_are_independent(tag: bytes) -> None:
    """Reject excess logs without truncating an accepted deposit."""
    validator = Log(DEPOSIT, (), b"\x07" + bytes(116))
    builder = Log(DEPOSIT, (), b"\x08" + bytes(68))
    output = output_with_receipts((validator,) * 64, (builder,) * 64)
    assert collect_deposit_requests(output, DEPOSIT) == [
        b"\x07" + bytes(116 * 64),
        b"\x08" + bytes(68 * 64),
    ]
    extra = validator if tag == b"\x07" else builder
    overflow = output_with_receipts(
        (validator,) * 64, (builder,) * 64, (extra,)
    )
    with pytest.raises(InvalidBlock, match="Deposit request limit exceeded"):
        collect_deposit_requests(overflow, DEPOSIT)
