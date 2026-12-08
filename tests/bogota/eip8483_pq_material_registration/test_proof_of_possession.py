"""
Proof of possession tests for
[EIP-8483: Post-Quantum Material Registration](https://eips.ethereum.org/EIPS/eip-8483).

A registration carries a leanXMSS signature by the registered key over that
key, the BLS key and the chain id, and the predeploys only queue it if that
proof verifies.

The predeploys' own tests, in sys-asm, cover each check that the verifier
makes. The test here runs the verifier in every client, for a proof that it
accepts and for one that it rejects.
"""

from dataclasses import replace

import pytest
from execution_testing import (
    Account,
    Alloc,
    Block,
    BlockchainTestFiller,
    EIPChecklist,
    Header,
    Requests,
    Transaction,
)

from .helpers import (
    PQRequestClass,
    call_results_relay,
    record_storage,
    with_both_registrations,
)
from .spec import PROOFS_OF_POSSESSION, ref_spec_8483

REFERENCE_SPEC_GIT_PATH = ref_spec_8483.git_path
REFERENCE_SPEC_VERSION = ref_spec_8483.version

pytestmark = [
    pytest.mark.valid_from("Bogota"),
    pytest.mark.execute(
        pytest.mark.skip(reason="Assumes the predeploys' genesis state")
    ),
]

VALID_PROOF = PROOFS_OF_POSSESSION.proofs[0]


@with_both_registrations
@EIPChecklist.SystemContract.Test.Inputs.Invalid(exact=True)
@EIPChecklist.SystemContract.Test.Inputs.Invalid.Crypto()
@EIPChecklist.SystemContract.Test.Inputs.Invalid.Corrupted()
def test_invalid_proof_rejected(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
    request_class: PQRequestClass,
) -> None:
    """
    A registration whose proof doesn't verify reverts and writes nothing:
    the same relay's registration with the valid proof is then stored as the
    queue's first item.
    """
    predeploy = request_class.system_contract_address
    fee = request_class.get_fee(0)
    # The valid proof with one bit of its last path node changed. The
    # verifier goes through all of it and only then misses the root.
    signature = VALID_PROOF.signature
    changed_bit = bytes(signature)[:-1] + bytes([signature[-1] ^ 1])
    invalid_proof = replace(
        VALID_PROOF, signature=type(signature)(changed_bit)
    )
    rejected = request_class.from_proof(invalid_proof).copy(fee=fee)
    accepted = request_class.from_proof(VALID_PROOF).copy(fee=fee)
    relay, data, relay_storage = call_results_relay(
        pre,
        [
            (predeploy, rejected.calldata, fee, False),
            (predeploy, accepted.calldata, fee, True),
        ],
    )
    record = accepted.with_source_address(relay)

    blockchain_test(
        pre=pre,
        blocks=[
            Block(
                txs=[Transaction(sender=pre.fund_eoa(), to=relay, data=data)],
                header_verify=Header(requests_hash=Requests(record)),
            )
        ],
        post={
            relay: Account(storage=relay_storage, balance=fee),
            predeploy: Account(balance=fee, storage=record_storage(record, 0)),
        },
    )
