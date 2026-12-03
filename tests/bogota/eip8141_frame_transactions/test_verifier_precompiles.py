"""
Tests calling the protocol verifiers of
[EIP-8141: Frame Transaction](https://eips.ethereum.org/EIPS/eip-8141)
from EVM code.

A protocol verifier is a claim-only address: it is valid only as the
verifier of a proof frame. Any other message call to it halts
exceptionally, inside a frame transaction and outside one, whatever its
input and the gas given to it.
"""

from typing import Dict

import pytest
from execution_testing import (
    Account,
    Address,
    Alloc,
    Bytes,
    CodeGasMeasure,
    Fork,
    Frame,
    Hash,
    Op,
    Signer,
    StateTestFiller,
    Transaction,
)
from execution_testing import Macros as Om

from .proof_helpers import DIGEST, LEANSPHINCS_KEY, P256_SIGNER
from .spec import Spec, ref_spec_8141

REFERENCE_SPEC_GIT_PATH = ref_spec_8141.git_path
REFERENCE_SPEC_VERSION = ref_spec_8141.version

pytestmark = pytest.mark.valid_from("Bogota")

SLOT_GAS_USED = 0
"""Storage slot of the gas the call consumes, where `CodeGasMeasure`
writes it."""

SLOT_RETURNDATA_SIZE = 1
"""Storage slot of the call's return data size."""

SURPLUS_GAS = 10_000
"""Gas given to a call beyond the verifier's cost."""

VERIFIER_GAS = {
    Spec.SECP256K1_VERIFIER: Spec.SECP256K1_VERIFIER_GAS,
    Spec.P256_VERIFIER: Spec.P256_VERIFIER_GAS,
    Spec.LEANSPHINCS_VERIFIER: Spec.LEANSPHINCS_VERIFIER_GAS,
}


@pytest.mark.parametrize(
    "verifier",
    [
        pytest.param(Spec.SECP256K1_VERIFIER, id="secp256k1"),
        pytest.param(Spec.P256_VERIFIER, id="p256"),
        pytest.param(Spec.LEANSPHINCS_VERIFIER, id="leansphincs"),
    ],
)
@pytest.mark.parametrize("call_op", [Op.CALL, Op.STATICCALL])
@pytest.mark.parametrize(
    "case",
    ["exact", "surplus", "zero_msg", "one_short", "invalid_proof"],
)
def test_verifier_precompile_evm_call(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    verifier: Address,
    call_op: Op,
    case: str,
) -> None:
    """
    Call a protocol verifier from a contract: the call halts, consuming
    all the gas given to it and returning nothing, and the caller carries
    on. It halts alike with a valid proof and the verifier's cost or
    more, one gas short of the cost, and with an invalid proof.

    The `zero_msg` case gives a valid signature of the zero word itself.
    """
    signers: Dict[Address, Signer] = {
        Spec.SECP256K1_VERIFIER: pre.fund_eoa(amount=0),
        Spec.P256_VERIFIER: P256_SIGNER,
        Spec.LEANSPHINCS_VERIFIER: LEANSPHINCS_KEY,
    }
    msg = Hash(0) if case == "zero_msg" else DIGEST
    signer = signers[verifier]
    verifier_input = Frame.proof(
        signer, msg=msg, proof=signer.sign_message(msg)
    ).data
    if case == "invalid_proof":
        verifier_input = Bytes(
            verifier_input[:-1] + bytes([verifier_input[-1] ^ 1])
        )

    cost = VERIFIER_GAS[verifier]
    call_gas = {"exact": cost, "one_short": cost - 1}.get(
        case, cost + SURPLUS_GAS
    )

    # A protocol verifier is warm only in a proof frame's own access
    # sets, so the call's access to it is cold.
    call = call_op(
        gas=call_gas,
        address=verifier,
        args_offset=0,
        args_size=len(verifier_input),
        ret_offset=0,
        ret_size=0,
    )
    code = (
        # The input is in memory before the measurement, so the call
        # expands none.
        Om.MSTORE(verifier_input)
        + CodeGasMeasure(
            code=call,
            extra_stack_items=1,
            sstore_key=SLOT_GAS_USED,
        )
        + Op.SSTORE(SLOT_RETURNDATA_SIZE, Op.RETURNDATASIZE)
    )
    storage = {
        # The call's own cost, then all the gas given to it.
        SLOT_GAS_USED: call.gas_cost(fork) + call_gas,
        SLOT_RETURNDATA_SIZE: 0,
    }
    caller = pre.deploy_contract(code=code + Op.STOP)

    state_test(
        pre=pre,
        tx=Transaction(sender=pre.fund_eoa(), to=caller),
        post={caller: Account(storage=storage)},
    )
