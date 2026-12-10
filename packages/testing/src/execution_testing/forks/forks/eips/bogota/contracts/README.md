# EIP-8483 contracts and proofs

## Bytecode

Bogota pre-allocates the runtime bytecode of the two registration predeploys.
They come from sys-asm#60 at `fa4dbd6`, and each one has the leanXMSS
verifier of `src/common/leanxmss.eas` in its own code:

| File | Contract | Source |
| --- | --- | --- |
| `validator_pq_registration_request.bin` | Validator registrations | sys-asm `bytecode/pq_validator_registrations/main.hex` |
| `builder_pq_registration_request.bin` | Builder registrations | sys-asm `bytecode/pq_builder_registrations/main.hex` |

Their init code, sys-asm `bytecode/<contract>/ctor.hex` at the same commit,
is in `validator_pq_registration_factory_deploy.json` and
`builder_pq_registration_factory_deploy.json` in
`tests/bogota/eip8483_pq_material_registration/`, which deploy it through
the EIP-7997 factory with provisional salts chosen to give `0x0000`-prefixed
addresses (`0x...2ed53` for validators, `0x...185c2` for builders).

The EIP doesn't set the addresses of the predeploys yet. The ones here are
provisional: they are the addresses that those deployments give, so they
change whenever the init code does. They are in `eip_8483.py` and in
`src/ethereum/forks/bogota/fork.py`.

## Ahead of the EIP

The validator bytecode is ahead of the text of EIP-8483, which still describes
the contracts of sys-asm `a38d73b` (`bindings-v0.23.0-beta.2`). The builder
contract here matches the EIP; the validator contract follows
`bindings-v0.23.0-beta.3`, where the unsigned part of validator `pq_data`
grew from 32 to 36 bytes:

| | EIP-8483 as merged | Here |
| --- | --- | --- |
| Validator `pq_data` / record | 68 / 136 bytes | 72 / 140 bytes |
| Validator request | 2010 bytes | 2014 bytes |
| Validator runtime bytecode | sys-asm `a38d73b` | sys-asm `fa4dbd6` |

The EIP's validator bytecode rejects every validator request here for its size.
The queue, the fee and the system call are the ones that the EIP describes;
validator records are four bytes wider, with the same 5-slot layout and 8
trailing zero bytes in the final slot instead of 12.

## Proofs of possession

The EIP-8483 registration contracts only queue a request with a proof of
possession of its leanXMSS key. A proof signs the chain ID, so the tests need
proofs for chain 1, the chain `fill` uses. They come from
[leanxmss-evm-verifier](https://github.com/ethereum/leanxmss-evm-verifier),
which has the generator that signs them with leanVM's implementation of
leanXMSS.

`leanxmss_pop_chain_1.json` holds five valid proofs for chain 1, taken from
the generator's `proofs` list at `b7378cb` (run from its `xmss/` directory)
and stripped to `chainId` and each proof's `blsPubkey`, `xmssPubkey`, and
`signature`:

```sh
cargo run --release -- pop --chain-id 1 --proofs 5 \
    --out /tmp/leanxmss_pop_chain_1.json
```

The rejected vectors that the generator also writes are left out: sys-asm
tests every contract rejection path against its own copy of the vectors.
