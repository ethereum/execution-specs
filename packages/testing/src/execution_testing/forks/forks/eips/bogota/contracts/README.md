# EIP-8483 contracts and proofs

## Bytecode

Bogota pre-allocates the runtime bytecode of the two EIP-8483 registration
predeploys and the standalone leanXMSS verifier they call via `STATICCALL`.
All three come from `ethereum/sys-asm#64` (`a20561b0`), with the verifier
vendored verbatim from `ethereum/lean-xmss` `v0.2` (`85ea0cc2`), matching
`ethereum/EIPs#12998` (`f0f4e775`, `hegota-devnet-2`). Once those PRs merge,
re-pin the commits below, `ref_spec_8483` in
`tests/bogota/eip8483_pq_material_registration/spec.py`, and
`ethpandaops/ethereum-genesis-generator`:

| File | Contract | Source |
| --- | --- | --- |
| `validator_pq_registration_request.bin` | Validator registrations and consolidations (547 bytes) | sys-asm `bytecode/pq_validator_registrations/main.hex` |
| `builder_pq_registration_request.bin` | Builder registrations (477 bytes) | sys-asm `bytecode/pq_builder_registrations/main.hex` |
| `leanxmss_verifier.bin` | Standalone leanXMSS verifier (780 bytes) | sys-asm `bytecode/lean-xmss/leanxmss.hex` (`lean-xmss` `evm/bytecode/leanxmss.hex`) |

The verifier runtime has keccak256
`0xd3ac6a26159bcd73f8cca31bc226f7d03d16c3ade23630c7f7f2073e1a85a560` and
implements `verify(bytes pk, bytes message, bytes sig) -> bool` (selector
`0xde8f50a1`) for the `n=20, H=32, v=80, w=4, T=160` leanXMSS scheme (40-byte
public keys `P || root`, 40-byte messages, 2,264-byte signatures starting with
a 4-byte big-endian leaf index), enforcing the exact 2,596-byte canonical ABI
encoding.

Both registration contracts accept leanXMSS proofs of possession at any leaf
index (2,264-byte signature: 4-byte big-endian leaf index followed by
`R || 80 chains || 32 siblings`), charge no fee and expose no fee getter
(non-system calls require `msg.value == 0` and empty calldata reverts), use
storage slot 0 solely as the inhibitor flag, and leave slot 1 unused so the
queue starts at slot 2. Their constructors are non-payable and write no
storage. A system call with non-empty calldata short-circuits before reading
the queue, storing `INHIBITOR` in slot 0 and returning empty data without
dequeuing or updating queue pointers.

Validator requests share a 5-slot queue layout (each record's first slot at
`4 + 5 * i` packs `sweep_threshold (2 B BE) ++ 0x00 * 10 ++ source_address
(20 B)`) and 150-byte records through two write paths:

- Registrations (2,394 bytes): 48-byte `validator_pubkey`, 80-byte `pq_data`
  (40-byte leanXMSS public key + 40 unsigned bytes, with `pq_data[0:32]` not
  all zero), 2-byte big-endian `sweep_threshold`, and 2,264-byte signature.
- Consolidations (128 bytes): 48-byte `validator_pubkey`, 32 zero bytes, and
  48-byte target validator BLS public key. No proof of possession is checked,
  the verifier is not called, and `sweep_threshold` is stored, logged, and
  dequeued as `0x0000`.

`LOG0` emits `sweep_threshold` big-endian as in calldata; the system call
dequeues `sweep_threshold` little-endian (matching SSZ `uint16`).

Builder requests carry 40 bytes of `pq_data` (40-byte leanXMSS public key,
108-byte records in 4 slots, 2,352-byte calldata) and have no consolidations,
no zero-prefix restriction, and no `sweep_threshold`.

The init code of each contract at the same commits (`ctor.hex` for the two
queues, `leanxmss_initcode.hex` for the verifier) lives in
`*_factory_deploy.json` under `tests/bogota/eip8483_pq_material_registration/`,
deployed through the EIP-7997 factory
`0x4e59b44847b379578588920cA78FbF26c0B4956C`:

- Verifier: salt `8465200` (`0x...00812b30`) ->
  `0xF6CC809047689a1aDf3cee4F53D6F1aA980c8483` (ends in `0c8483`, hardcoded in
  sys-asm `src/common/pq_pop.eas`, trie nibble `a`).
- Validator registrations: salt `79058036` (`0x...04b65474`) ->
  `0x49712d0f0EB49256e45299F9b50F1Df6080A8483` (ends in `0a8483`, trie nibble
  `d`).
- Builder registrations: salt `58387999` (`0x...037aee1f`) ->
  `0x6314E499445033fc9Cd5facdde35275e550B8483` (ends in `0b8483`, trie nibble
  `5`).

Changing the verifier salt or init code changes its address, which changes
both queue runtimes, their init code, and their `CREATE2` addresses.

## Proofs of possession

Each registration contract requires a valid leanXMSS proof of possession over
`m0 || bytes8(0)`, where
`m0 = keccak256(pop_domain || uint256(chainid) || bls_pubkey || xmss_pubkey)`
with role-specific domains:

- Validator: `keccak256("leanXMSS validator registration proof of possession v1")`
- Builder: `keccak256("leanXMSS builder registration proof of possession v1")`

Because `fill` uses chain ID 1, `leanxmss_pop_chain_1.json` holds five valid
validator proofs (`validatorProofs`) and five valid builder proofs
(`builderProofs`) for chain 1 at leaves `0x00000000`, `0xa5c37e19`,
`0xffffffff`, `0x6ae60bcd`, and `0x9b226a10`, generated with distinct seeds per
role so no leanXMSS key reuses a leaf across domains.

Each entry is generated deterministically from `ethereum/lean-xmss` `v0.2`
(`85ea0cc2`) using `evm/xmss.py`:

- `seed = keccak256(f"eip8483-chain1-{role}-seed-{i}")`
- `bls_pubkey = keccak256(f"eip8483-chain1-{role}-bls0-{i}") || keccak256(f"eip8483-chain1-{role}-bls1-{i}")[:16]`
- `xmss_pubkey, sk = xmss.keygen_range(seed, leaf, leaf)`
- `signature = xmss.sign(sk, leaf, m0 + bytes(8))` (2,264 bytes starting with
  `leaf.to_bytes(4, "big")`, checked with `xmss.verify`)

Rejected cryptographic vectors are left out: `ethereum/lean-xmss` and `sys-asm`
already test the full verifier rejection matrix.

## Draft EIP-8394 deposit runtimes

These test fixtures decode the runtime hex from
`ethereum/sys-asm#67` at `5b54a1a27cb96f61f06d4a372a7e71f19225c4ad`.

- `eip8394_deposit_registry.bin` from `bytecode/deposit/registry/main.hex` (1284 bytes),
  SHA-256 `a19063d0cf1be167f5dfe2a76da3369bae759fbc0dc0a45a0e751f4433df9211`.
- `eip8394_deposit_stateless.bin` from `bytecode/deposit/stateless/main.hex` (890 bytes),
  SHA-256 `75668a56b09e3f86a67c5d3614109b615f84a62e6cb00de622afe7c27d4b4dca`.

The fixtures retain the verifier address embedded in sys-asm #67, which
differs from the EIP-8483 predeploy address above. The deposit hook tests
exercise admission and reset without invoking the verifier. The runtime
license is in `eip8394-deposit-LICENSE`.

### System Registry integration fixture

`eip8394_system_registry.bin` (191 bytes) decodes
`bytecode/pq_registry/main.hex` from
`ethereum/sys-asm#65` at `4f7bc49656fa55dab4c2ec8ef5dedada2159ebb6`.
Its SHA-256 is `6ef0d8bff59875a6983eed5a9c416af6eff94a96ab1ce0e721581bfdb505a9b5`.
The upstream license is in `eip8394-system-registry-LICENSE`.

The registry test preallocates the runtime at the deposit runtime's
provisional address `0x8395`, with the constructor's initial SYSTEM
grant. SYSTEM uses `setAuthority(address,bool)` to authorize the
deposit contract as a writer before the first successful deposit. The
stateless test runs without a registry account.

`eip8394_deposit_proofs.json` copies signed deposit vectors from
`system-contracts` commit `9c0f4e1670d96e86e95159734b9b1fef4689a7e1`,
path `tests/fixtures/izar_deposit_vectors.json`. The integration test
installs the EIP-8483 verifier runtime at the legacy address embedded
in the #67 binaries. This address alias is limited to the test fixture.
