# EIP-8483 contracts and proofs

## Bytecode

Bogota pre-allocates the runtime bytecode of the two registration predeploys.
They come from sys-asm#60 at `8613ef5`, and each one has the leanXMSS
verifier of `src/common/leanxmss.eas` in its own code:

| File | Contract | Source |
| --- | --- | --- |
| `pq_validator_registrations.bin` | Validator registrations | sys-asm `bytecode/pq_validator_registrations/main.hex` |
| `pq_builder_registrations.bin` | Builder registrations | sys-asm `bytecode/pq_builder_registrations/main.hex` |

Their init code, sys-asm `bytecode/<contract>/ctor.hex` at the same commit,
is in the `<contract>_factory_deploy.json` files of
`tests/bogota/eip8483_pq_material_registration/`, which deploy it through
the EIP-7997 factory. Their salt is zero until the EIP chooses one.

## Proofs of possession

The EIP-8483 registration contracts only queue a request with a proof of
possession of its leanXMSS key. A proof signs the chain ID, so the tests need
proofs for chain 1, the chain `fill` uses. These files come from
[leanxmss-evm-verifier](https://github.com/ethereum/leanxmss-evm-verifier),
which has the generator that signs the proofs.

`leanxmss_pop_chain_1.json` has 17 valid proofs for chain ID 1, each with
its own XMSS and BLS key, and two that the contracts reject: `wrongLeaf` is
signed at leaf 1, and `noDomain` signs the message without the domain. The
generator writes it at `e1201be`, run from its `xmss/` directory:

```sh
cargo run --release -- --chain-id 1 --proofs 17 \
    --out <this directory>/leanxmss_pop_chain_1.json
```

`leanxmss_pop_chain_31337.json` is `contracts/test/vectors/leanxmss_pop.json`
at `e1201be`, the proofs that the contract tests of sys-asm send. On chain 1
its proofs are valid proofs for another chain, which the contracts reject.
