"""Benchmark the EIP-8272 recent root validation operation."""

from typing import Dict, List

import pytest
from execution_testing import (
    Account,
    Alloc,
    BenchmarkTestFiller,
    Block,
    Fork,
    Op,
    Transaction,
)

from tests.bogota.eip8272_recent_roots.spec import (
    Spec,
    entry_hash,
    source_id,
    storage_key,
    validation_tuple,
)


CURRENT_SLOT = 10_000
"""Slot of the benchmark block."""


@pytest.mark.valid_from("Bogota")
@pytest.mark.pre_alloc_mutable
def test_recent_root_validation(
    benchmark_test: BenchmarkTestFiller,
    pre: Alloc,
    fork: Fork,
    gas_benchmark_value: int,
) -> None:
    """
    Benchmark the validation operation with the maximum number of valid
    references, each reading a distinct storage key.
    """
    reference_slot = CURRENT_SLOT - 1
    source_address = pre.fund_eoa(amount=0)
    storage: Dict[int, int] = {}
    references: List[bytes] = []
    for index in range(Spec.MAX_RECENT_ROOT_REFERENCES):
        source = source_id(source_address, index.to_bytes(32, "big"))
        root = (0xA000 + index).to_bytes(32, "big")
        key = storage_key(source, reference_slot)
        storage[key] = int.from_bytes(
            entry_hash(source, reference_slot, root), "big"
        )
        references.append(validation_tuple(source, reference_slot, root))

    pre[Spec.RECENT_ROOT_ADDRESS] = Account(
        nonce=Spec.RECENT_ROOT_NONCE,
        code=Spec.RECENT_ROOT_CODE,
        storage=storage,
    )

    setup = Op.CALLDATACOPY(0, 0, Op.CALLDATASIZE)
    attack_block = Op.POP(
        Op.STATICCALL(
            gas=Op.GAS,
            address=Spec.RECENT_ROOT_ADDRESS,
            args_size=Op.CALLDATASIZE,
        ),
    )
    attacker = pre.deploy_contract(
        code=setup + Op.JUMPDEST + attack_block + Op.JUMP(len(setup))
    )

    sender = pre.fund_eoa()
    gas_limit_cap = fork.transaction_gas_limit_cap() or gas_benchmark_value
    txs = []
    remaining_gas = gas_benchmark_value
    while remaining_gas > 0:
        gas_limit = min(remaining_gas, gas_limit_cap)
        txs.append(
            Transaction(
                to=attacker,
                data=b"".join(references),
                gas_limit=gas_limit,
                sender=sender,
            )
        )
        remaining_gas -= gas_limit

    benchmark_test(blocks=[Block(txs=txs, slot_number=CURRENT_SLOT)])
