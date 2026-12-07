# Transition Tool Support

The following transition tools are supported by the framework:

| Client | `t8n` Tool | Tracing Support |
| -------| ---------- | --------------- |
| [ethereum/evmone](https://github.com/ethereum/evmone) | `evmone t8n` | Yes |
| [ethereum/execution-specs](https://github.com/ethereum/execution-specs) | [`ethereum-spec-evm t8n`](https://github.com/ethereum/execution-specs/tree/e50432d044728f59a51ebf284f1fdf638b41aff4/packages/testing/src/execution_testing/evm_tools/t8n) | Yes |
| [ethereumjs](https://github.com/ethereumjs/ethereumjs-monorepo) | [`ethereumjs-t8ntool.sh`](https://github.com/ethereumjs/ethereumjs-monorepo/tree/master/packages/vm/test/t8n) | No |
| [ethereum/go-ethereum](https://github.com/ethereum/go-ethereum) | [`evm t8n`](https://github.com/ethereum/go-ethereum/tree/master/cmd/evm) | Yes |
| [besu-eth/besu](https://github.com/besu-eth/besu/tree/main/ethereum/evmtool) | [`evmtool t8n-server`](https://github.com/besu-eth/besu/tree/main/ethereum/evmtool) | Yes             |
| [lambdaclass/ethrex](https://github.com/lambdaclass/ethrex) | [`ethrex-evm t8n`](https://github.com/lambdaclass/ethrex/tree/main/tooling/ethrex-evm) | No |
| [status-im/nimbus-eth1](https://github.com/status-im/nimbus-eth1) | [`t8n`](https://github.com/status-im/nimbus-eth1/blob/master/tools/t8n/readme.md) | Yes |

## Fork transitions

The filler resolves every block of a transition test to the fork whose rules apply to it and passes that fork's name in `--state.fork` (or the server request's `state.fork` field). External tools therefore see `BPO2` for the blocks before the boundary of `BPO2ToAmsterdamAtTime15k` and `Amsterdam` from the boundary on; they never see the transition name and cannot tell the fork block from a later one.

The in-process EELS t8n also receives the timestamp at which the test's chain switches to a new spec fork, and passes it to the spec's `is_fork_block` as a `ByTimestamp` criteria. The block's fork name says which rules the block runs on; the timestamp says where the switch happens. The spec, not the t8n, decides whether the block is the fork block, the first block at or after the switch, which runs the EIP-8253 nonce update over the test's zero-nonce storage accounts. The timestamp is zero, so no block is the fork block, when the chain stays on one spec fork throughout: in a test that is not a transition, and in a transition into a BPO scenario of the same spec fork, such as `BogotaToBPOIncreaseAtTime15k`. The `ethereum-spec-evm t8n` command has no input for the timestamp or for the account list, so it updates no account.
