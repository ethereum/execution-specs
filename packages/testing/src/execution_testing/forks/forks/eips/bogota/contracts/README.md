# EIP-8483 contracts and proofs

## Bytecode

Bogota pre-allocates the runtime bytecode of the two EIP-8483 registration
predeploys and the standalone leanXMSS verifier they call via `STATICCALL`.
The runtime and init code for all three contracts come from the
[`main` branch of `ethereum/sys-asm`][sys-asm] at [`6eedcea1`][revision].
The verifier is a verbatim copy from `ethereum/lean-xmss` `v0.2` (`85ea0cc2`).

[sys-asm]: https://github.com/ethereum/sys-asm/tree/main/bytecode
[revision]: https://github.com/ethereum/sys-asm/tree/6eedcea154707b6e8405cd4eb0863e3fe9f7f1ba/bytecode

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
queue starts at slot 2. Their constructors write no storage and do not check
`callvalue` (unlike the standalone verifier's non-payable constructor), so
deployment transactions should send zero value to avoid trapping ETH. A system
call with non-empty calldata short-circuits before reading the queue, storing
`INHIBITOR` in slot 0 and returning empty data without dequeuing or updating
queue pointers.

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

The `*_factory_deploy.json` files under
`tests/bogota/eip8483_pq_material_registration/` contain the init code
(`ctor.hex` for each queue and `leanxmss_initcode.hex` for the verifier) and
the salts for deployment through the EIP-7997 factory
`0x4e59b44847b379578588920cA78FbF26c0B4956C`.

- Verifier: salt `8465200` (`0x...00812b30`) ->
  `0xF6CC809047689a1aDf3cee4F53D6F1aA980c8483` (ends in `0c8483`, hardcoded in
  sys-asm `src/common/pq_pop.eas`, trie nibble `a`).
- Validator registrations: salt `2027595` (`0x...001ef04b`) ->
  `0x8b60B223EedAaffD3d87794C0233a8cB540a8483` (ends in `0a8483`, trie nibble
  `b`).
- Builder registrations: salt `8768294` (`0x...0085cb26`) ->
  `0xfdA7E1f25B9142e1E4E3e2B01cF8Be40620b8483` (ends in `0b8483`, trie nibble
  `8`).

Changing the verifier salt or init code changes its address, which changes
both queue runtimes, their init code, and their `CREATE2` addresses.

Keep the predeploy addresses and bytecode in
`ethpandaops/ethereum-genesis-generator` in sync with
[EIP-8483](https://eips.ethereum.org/EIPS/eip-8483).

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

## Draft EIP-8394 registry-backed deposit runtime

The top-up methods share capacity with deposits in their role. Validator
and builder top-up logs use tags 0x09 and 0x0a and contain an XMSS public
key and a little-endian Gwei amount.

The [EIP-8394 draft](https://github.com/ethereum/EIPs/pull/12968)
defines the request encodings. The fixture decodes the runtime built by
[sys-asm PR #67](https://github.com/ethereum/sys-asm/pull/67) at
`bfc4d0fad901027ef829bdcd86a3a2c6a1305571`.

- `eip8394_deposit_registry.bin` from `bytecode/deposit/main.hex` (2700 bytes),
  SHA-256 `077080ea6689a16650490d6d96f38cc70c8fd7858fdddc0b1a8a34577b96e4f0`.

The fixtures retain the verifier address embedded in sys-asm #67, which
differs from the EIP-8483 predeploy address above. The deposit hook tests
exercise admission and reset without invoking the verifier. The runtime
license is in `eip8394-deposit-LICENSE`.

### Deposit signing fixtures

`eip8394_deposit_proofs.json` copies the current local `system-contracts`
`tests/fixtures/izar_deposit_vectors.json` with fresh test keys and the
Izar `v1` signing labels. The integration test
installs the EIP-8483 verifier runtime at the legacy address embedded
in this deposit runtime, inherited from sys-asm #67. This address alias is
limited to the test fixture.

## Draft System Registry runtime

The [System Registry draft](https://github.com/ethereum/EIPs/pull/13053)
defines a standalone predeploy used by the deposit contract.
`system_registry.bin` (191 bytes) decodes
`bytecode/registry/main.hex` from
[sys-asm PR #67](https://github.com/ethereum/sys-asm/pull/67) at
`bfc4d0fad901027ef829bdcd86a3a2c6a1305571`.
Its SHA-256 is `6ef0d8bff59875a6983eed5a9c416af6eff94a96ab1ce0e721581bfdb505a9b5`.
The upstream license is in `system-registry-LICENSE`.

The Bogota registry installer allocates the runtime in the fork
pre-state, seeds the initial SYSTEM grant, and installs the initial
application values. The allocation adds no BAL entries.

For EIP-8394, the deposit spec derives the occupied values from the
validator and builder keys in the finalized post-dequeue snapshot.
The integration fixture uses `0x8395` as the registry address and
grants writer access to the deposit contract separately.

### Experimental Merkle-authenticated registry backfill

`registry_backfill.bin` (1544 bytes) is the deployed runtime from
`RegistryBackfill.sol`. Build with Solidity 0.8.34, EVM version Prague,
optimizer enabled with 200 runs, no bytecode hash and no CBOR metadata.
SHA-256 `7cd246350e36dbba30b2b8e2d4054b7349275862a020ea94fd82fa79685de231`.

The pre-state seeds the registry address, snapshot root and batch count
in slots 0, 1 and 2. Slot 3 tracks the next batch. Each entry is a role
byte (0 for validator, 1 for builder) followed by a 40-byte public key.
A leaf hashes byte 0, the big-endian uint64 batch index and the packed
entries. An internal node hashes byte 1 followed by its left and right
child hashes. Pad the leaf level to a power of two with zero hashes.

One required system call applies up to 1,024 entries. The test allocates
the migrator and grants it registry write permission. The migration
snapshot source, fork scheduling, installation and final deposit
activation remain fork-integration inputs.
