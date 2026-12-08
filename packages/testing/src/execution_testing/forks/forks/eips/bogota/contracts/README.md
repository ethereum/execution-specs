# EIP-8483 contracts and proofs

## Bytecode

Bogota pre-allocates the runtime bytecode of the two registration predeploys.
They come from sys-asm#60 at `894003a`, and each one has the leanXMSS
verifier of `src/common/leanxmss.eas` in its own code:

| File | Contract | Source |
| --- | --- | --- |
| `pq_validator_registrations.bin` | Validator registrations | sys-asm `bytecode/pq_validator_registrations/main.hex` |
| `pq_builder_registrations.bin` | Builder registrations | sys-asm `bytecode/pq_builder_registrations/main.hex` |

Their init code, sys-asm `bytecode/<contract>/ctor.hex` at the same commit,
is in the `<contract>_factory_deploy.json` files of
`tests/bogota/eip8483_pq_material_registration/`, which deploy it through
the EIP-7997 factory with provisional salts chosen to give `0x0000`-prefixed
addresses (`0x...5f93` for validators, `0x...137e8` for builders).

The EIP doesn't set the addresses of the predeploys yet. The ones here are
provisional: they are the addresses that those deployments give, so they
change whenever the init code does. They are in `eip_8483.py` and in
`src/ethereum/forks/bogota/fork.py`.

## Ahead of the EIP

This bytecode is ahead of the text of EIP-8483, which still describes the
contracts of sys-asm `032311a`. Those verify leanXMSS with two layers, and
the ones here verify leanVM's leanXMSS with one tree:

| | EIP-8483 as merged | Here |
| --- | --- | --- |
| Proof of possession | 2404 bytes | 1556 bytes |
| Validator request | 2516 bytes | 1668 bytes |
| Builder request | 2484 bytes | 1636 bytes |
| Runtime bytecode | sys-asm `032311a` | sys-asm `894003a` |

The EIP's bytecode rejects every request here for its size. The queue, the
records, the fee and the system call are the ones that the EIP describes.

## Proofs of possession

The EIP-8483 registration contracts only queue a request with a proof of
possession of its leanXMSS key. A proof signs the chain ID, so the tests need
proofs for chain 1, the chain `fill` uses. They come from
[leanxmss-evm-verifier](https://github.com/ethereum/leanxmss-evm-verifier),
which has the generator that signs them with leanVM's implementation of
leanXMSS.

`leanxmss_pop_chain_1.json` holds five valid proofs for chain 1, taken from
the generator's `proofs` list at `d5b0ac0` (run from its `xmss/` directory)
and stripped to `chainId` and each proof's `blsPubkey`, `xmssPubkey`, and
`signature`:

```sh
cargo run --release -- pop --chain-id 1 --proofs 5 \
    --out /tmp/leanxmss_pop_chain_1.json
```

The rejected vectors that the generator also writes are left out: sys-asm
tests every contract rejection path against its own copy of the vectors.
