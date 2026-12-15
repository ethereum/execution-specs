# EIP-8483 contracts and proofs

## Bytecode

Bogota pre-allocates the runtime bytecode of the two EIP-8483 registration
predeploys and the standalone leanXMSS verifier they call via `STATICCALL`.
All three come from `ethereum/sys-asm#62` at `31048c87` (with the verifier
vendored verbatim from `ethereum/lean-xmss` `main` at `58a2b864`):

| File | Contract | Source |
| --- | --- | --- |
| `validator_pq_registration_request.bin` | Validator registrations (517 bytes) | sys-asm `bytecode/pq_validator_registrations/main.hex` |
| `builder_pq_registration_request.bin` | Builder registrations (505 bytes) | sys-asm `bytecode/pq_builder_registrations/main.hex` |
| `leanxmss_verifier.bin` | Standalone leanXMSS verifier (761 bytes) | sys-asm `vendor/lean-xmss/leanxmss.hex` (`lean-xmss` `evm/bytecode/leanxmss.hex`) |

The verifier runtime has keccak256
`0x2a359a3cc911e527523a68d0e415219970a29ad71e015671ca789086827eb754` and
implements
`verify(bytes20 root, bytes20 P, uint32 e, bytes32 m0, bytes8 m1, bytes sig) -> bool`
(selector `0x78fdd364`) for the `n=20, H=32, v=80, w=4, T=160` leanXMSS scheme
(40-byte public keys, 40-byte messages, 2,260-byte signatures).

Both registration contracts accept leanXMSS proofs of possession at any leaf
index (4-byte big-endian leaf index followed by the 2,260-byte signature, so
2,264 bytes total), charge a constant registration fee of 0.0005 ETH before and
after activation, use storage slot 0 solely as the inhibitor flag, and leave
slot 1 unused so the queue starts at slot 2. Their constructors write no
storage. Validator requests carry 80 bytes of `pq_data` (40-byte leanXMSS
public key + 40 unsigned bytes, 148-byte records in 5 slots, 2,392-byte
calldata); builder requests carry 40 bytes of `pq_data` (40-byte leanXMSS
public key, 108-byte records in 4 slots, 2,352-byte calldata).

The init code of each contract at the same commits (`ctor.hex` for the two
queues, `leanxmss_initcode.hex` for the verifier) lives in
`*_factory_deploy.json` under `tests/bogota/eip8483_pq_material_registration/`,
deployed through the EIP-7997 factory
`0x4e59b44847b379578588920cA78FbF26c0B4956C`:

- Verifier: placeholder salt `42` (`0x...002a`) ->
  `0xEF9df76BFB80819dB58B480FD4bfE3B623E79ABF` (hardcoded in sys-asm
  `src/common/pq_pop.eas`).
- Validator registrations: provisional salt `0x...3652` ->
  `0x00008c3762c281b0aeE4831230d8C5ED5D65c964` (smallest salt whose deployed
  address starts with `0x0000` and whose 20-byte address hash does not start
  with nibble `7` or `8`).
- Builder registrations: provisional salt `0x...03c9ac` ->
  `0x00001F97d1872Df5cd974f1f686566c54A45DfaA` (same rule; earlier salt
  `0xfb26` deploys a `0x0000`-prefixed address whose hash starts with nibble
  `7`, which collides with `tests/mpt/`).

All three addresses are provisional. Changing the verifier salt or init code
changes its address, which changes both queue runtimes, their init code, and
their `CREATE2` addresses. This branch targets the `sys-asm#62` (`31048c87`)
devnet-1 revision rather than published `EIP-8483` master (which still has the
72/36-byte layout with validator consolidation target and sweep threshold and
does not yet reflect the standalone verifier); re-sync the addresses,
`ref_spec_8483`, and `ethpandaops/ethereum-genesis-generator#359` once the EIP
and `sys-asm` converge.

## Proofs of possession

Both registration contracts require a valid leanXMSS proof of possession over
`m0 || bytes8(0)`, where
`m0 = keccak256(keccak256("leanXMSS registration proof of possession v1") || uint256(chainid) || bls_pubkey || xmss_pubkey)`.
Because `fill` uses chain ID 1, `leanxmss_pop_chain_1.json` holds five valid
proofs for chain 1 at leaves `0x00000000`, `0xa5c37e19`, `0xffffffff`,
`0x6ae60bcd`, and `0x9b226a10`.

Each entry is generated deterministically from `ethereum/lean-xmss` at
`58a2b864` using `evm/xmss.py` (`keccak256` from pycryptodome / `ethereum`,
`shake256` from `hashlib`):

- `seed = keccak256(f"eip8483-chain1-seed-{i}")`
- `bls_pubkey = keccak256(f"eip8483-chain1-bls0-{i}") || keccak256(f"eip8483-chain1-bls1-{i}")[:16]`
- `xmss_pubkey, sk = xmss.keygen_range(seed, leaf, leaf)`
- `raw_sig = xmss.sign(sk, leaf, m0 + bytes(8))` (2,260 bytes, checked with
  `xmss.verify`)
- `signature = leaf.to_bytes(4, "big") + raw_sig` (2,264 bytes)

Rejected cryptographic vectors are left out: `ethereum/lean-xmss` and `sys-asm`
already test the full verifier rejection matrix.
