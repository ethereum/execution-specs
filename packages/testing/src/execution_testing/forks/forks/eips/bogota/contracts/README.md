# EIP-8483 contracts and proofs

## Bytecode

Bogota pre-allocates the runtime bytecode of the two registration predeploys.
They come from sys-asm#62 at `2b0cdb69`, and each one has the leanXMSS
verifier of `src/common/leanxmss.eas` in its own code:

| File | Contract | Source |
| --- | --- | --- |
| `validator_pq_registration_request.bin` | Validator registrations (1,089 bytes) | sys-asm `bytecode/pq_validator_registrations/main.hex` |
| `builder_pq_registration_request.bin` | Builder registrations (1,071 bytes) | sys-asm `bytecode/pq_builder_registrations/main.hex` |

Both contracts accept leanXMSS proofs of possession at any leaf index, charge
a constant registration fee of 0.0005 ETH before and after activation, use
storage slot 0 solely as the inhibitor flag, and leave slot 1 unused so the
queue starts at slot 2. Their constructors write no storage.

Their init code, sys-asm `bytecode/<contract>/ctor.hex` at the same commit,
is in `validator_pq_registration_factory_deploy.json` and
`builder_pq_registration_factory_deploy.json` in
`tests/bogota/eip8483_pq_material_registration/`, which deploy it through
the EIP-7997 factory with the provisional vanity salts from
`ethpandaops/ethereum-genesis-generator#359` (`0x0000...008483` for
validators, `0x0000...0b8483` for builders).

The EIP doesn't set the addresses of the predeploys yet. The ones here are
provisional: they are the addresses that those deployments give, so they
change whenever the init code does. They are in `eip_8483.py` and in
`src/ethereum/forks/bogota/fork.py`.

## Proofs of possession

The EIP-8483 registration contracts only queue a request with a proof of
possession of its leanXMSS key at any leaf index. A proof signs the chain ID,
so the tests need proofs for chain 1, the chain `fill` uses. They come from
[leanxmss-evm-verifier](https://github.com/ethereum/leanxmss-evm-verifier),
which has the generator that signs them with leanVM's implementation of
leanXMSS.

`leanxmss_pop_chain_1.json` holds five valid proofs for chain 1 (at leaves
`0`, `0xa5c37e19`, `0xffffffff`, and two drawn leaves), taken from the
generator's `proofs` list at `b3aedfb` (run from its `xmss/` directory) and
stripped to `chainId` and each proof's `blsPubkey`, `xmssPubkey`, and
`signature`:

```sh
cargo run --release -- pop --chain-id 1 --proofs 5 \
    --out /tmp/leanxmss_pop_chain_1.json
```

The rejected vectors that the generator also writes are left out: sys-asm
tests every contract rejection path against its own copy of the vectors.
