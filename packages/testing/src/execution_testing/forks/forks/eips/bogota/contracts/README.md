# EIP-8483 contracts and proofs

## Bytecode

Bogota pre-allocates the runtime bytecode of the two EIP-8483 registration
predeploys and the standalone leanXMSS verifier they call via `STATICCALL`.
All three come from `ethereum/sys-asm#62` at `bc5fa024` (with the verifier
vendored verbatim from `ethereum/lean-xmss` `main` at `68163947`, and the
validator interface matching `ethereum/EIPs#12927` at `93d91e25`):

| File | Contract | Source |
| --- | --- | --- |
| `validator_pq_registration_request.bin` | Validator registrations and consolidations (562 bytes) | sys-asm `bytecode/pq_validator_registrations/main.hex` |
| `builder_pq_registration_request.bin` | Builder registrations (496 bytes) | sys-asm `bytecode/pq_builder_registrations/main.hex` |
| `leanxmss_verifier.bin` | Standalone leanXMSS verifier (781 bytes) | sys-asm `vendor/lean-xmss/leanxmss.hex` (`lean-xmss` `evm/bytecode/leanxmss.hex`) |

The verifier runtime has keccak256
`0xbe4bd15338f144d69c6c101b759315ee9097619a6456b6e12d2ce58d33dd6625` and
implements
`verify(bytes20 root, bytes20 P, bytes32 m0, bytes8 m1, bytes sig) -> bool`
(selector `0xfa09dd53`) for the `n=20, H=32, v=80, w=4, T=160` leanXMSS scheme
(40-byte public keys, 40-byte messages, 2,264-byte signatures starting with a
4-byte little-endian leaf index).

Both registration contracts accept leanXMSS proofs of possession at any leaf
index (2,264-byte signature: 4-byte little-endian leaf index followed by
`R || 80 chains || 32 siblings`), charge a constant fee of 0.0005 ETH before
and after activation, use storage slot 0 solely as the inhibitor flag, and
leave slot 1 unused so the queue starts at slot 2. Their constructors write no
storage.

Validator requests share a 5-slot queue layout (slot 0 packs
`sweep_threshold (2 B) ++ 0x00 * 10 ++ source_address (20 B)`) and 150-byte
`LOG0`/dequeue records (`source_address ++ validator_pubkey ++ pq_data ++
sweep_threshold`), through two write paths:

- Registrations (2,394 bytes): 48-byte `validator_pubkey`, 80-byte `pq_data`
  (40-byte leanXMSS public key + 40 unsigned bytes, with `pq_data[0:32]` not
  all zero), 2-byte little-endian `sweep_threshold`, and 2,264-byte signature.
- Consolidations (128 bytes): 48-byte `validator_pubkey`, 32 zero bytes, and
  48-byte target validator BLS public key. No proof of possession is checked,
  the verifier is not called, and `sweep_threshold` is stored and logged as
  `0x0000`.

Builder requests carry 40 bytes of `pq_data` (40-byte leanXMSS public key,
108-byte records in 4 slots, 2,352-byte calldata) and have no consolidations,
no zero-prefix restriction, and no `sweep_threshold`.

The init code of each contract at the same commits (`ctor.hex` for the two
queues, `leanxmss_initcode.hex` for the verifier) lives in
`*_factory_deploy.json` under `tests/bogota/eip8483_pq_material_registration/`,
deployed through the EIP-7997 factory
`0x4e59b44847b379578588920cA78FbF26c0B4956C`:

- Verifier: placeholder salt `42` (`0x...002a`) ->
  `0x55A0529f56631235589839885Be55f8a40f704f8` (hardcoded in sys-asm
  `src/common/pq_pop.eas`, trie nibble `3`).
- Validator registrations: provisional salt `0x...037b93` ->
  `0x000014Ed7CE674078324D6D3Ee18E90B21B0352A` (smallest salt whose deployed
  address starts with `0x0000` and whose 20-byte address hash does not start
  with nibble `5`, `7`, or `8`; earlier salt `0x89a7` hashes to nibble `5`,
  which collides with `ADDR_EXT_MERGE_TRIO` in `tests/mpt/`; trie nibble `1`).
- Builder registrations: provisional salt `0x...00a6af` ->
  `0x00008B81f8fF6AC0b35b7a431dAF335d9748A88F` (same rule; trie nibble `6`).

All three addresses are provisional. Changing the verifier salt or init code
changes its address, which changes both queue runtimes, their init code, and
their `CREATE2` addresses. This branch targets the `sys-asm#62` (`bc5fa024`)
devnet-1 revision assuming `ethereum/EIPs#12927` (`93d91e25`) and
`ethereum/lean-xmss` (`68163947`); re-sync the addresses, `ref_spec_8483`, and
`ethpandaops/ethereum-genesis-generator#359` once the EIP and `sys-asm`
converge.

## Proofs of possession

Both registration contracts require a valid leanXMSS proof of possession over
`m0 || bytes8(0)`, where
`m0 = keccak256(keccak256("leanXMSS registration proof of possession v1") || uint256(chainid) || bls_pubkey || xmss_pubkey)`.
Because `fill` uses chain ID 1, `leanxmss_pop_chain_1.json` holds five valid
proofs for chain 1 at leaves `0x00000000`, `0xa5c37e19`, `0xffffffff`,
`0x6ae60bcd`, and `0x9b226a10`.

Each entry is generated deterministically from `ethereum/lean-xmss` at
`68163947` using `evm/xmss.py`:

- `seed = keccak256(f"eip8483-chain1-seed-{i}")`
- `bls_pubkey = keccak256(f"eip8483-chain1-bls0-{i}") || keccak256(f"eip8483-chain1-bls1-{i}")[:16]`
- `xmss_pubkey, sk = xmss.keygen_range(seed, leaf, leaf)`
- `signature = xmss.sign(sk, leaf, m0 + bytes(8))` (2,264 bytes starting with
  `leaf.to_bytes(4, "little")`, checked with `xmss.verify`)

Rejected cryptographic vectors are left out: `ethereum/lean-xmss` and `sys-asm`
already test the full verifier rejection matrix.
