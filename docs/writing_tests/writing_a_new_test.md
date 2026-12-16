# Writing a New Test

## Test Functions

Every test case is defined as a Python function that implements a single `StateTest` or `BlockchainTest` using the `state_test` or `blockchain_test` objects made available by the framework ([learn how to decide on a test type](./types_of_tests.md#deciding-on-a-test-type)). Test cases, and the respective test modules, must fulfill the following requirements:

| Requirement                                                            | When                                        |
| -----------------------------------------------------------------------|---------------------------------------------|
| Be [decorated with validity markers](#specifying-which-forks-tests-are-valid-for) | If the test case is not valid for all forks |
| Use one of `state_test` or `blockchain_test` [in its function arguments](#the-state_test-and-blockchain_test-test-function-arguments) | Always |
| Call the `state_test` or `blockchain_test` in its test body                                                                           | Always |
| Add a [reference version of the EIP spec](./reference_specification.md) under test | Test path contains `eip`  |

### Specifying which Forks Tests are Valid For

Test cases can (and it most cases should) be decorated with one or more "validity markers" that define which the forks the test is valid for. This is achieved by applying:

- `pytest.mark.valid_from(FORK)` and/or `pytest.mark.valid_until(FORK)`

or

- `pytest.mark.valid_at_transition_to(FORK)` (requires the `fork` parameter to use the `TransitionFork` type instead of `Fork`, see [Transition Fork Tests](#transition-fork-tests))

markers on either the test function, test class or test module level:

=== "Function"

    ```python
    import pytest

    @pytest.mark.valid_from("Berlin")
    @pytest.mark.valid_until("London")
    def test_access_list(state_test: StateTestFiller, fork: Fork):
    ```

=== "Class"

    ```python
    import pytest


    @pytest.mark.valid_from("Shanghai")
    class TestMultipleWithdrawalsSameAddress:
    ```

=== "Module"

    ```python
    import pytest

    pytestmark = pytest.mark.valid_from("Shanghai")
    ```

The [`execution_testing.forks`](../library/execution_testing_forks.md) package defines the available forks and provides the following helpers that return all forks within the specified range:

- [forks_from](../library/execution_testing_forks.md#execution_testing.forks.forks_from)
- [forks_from_until](../library/execution_testing_forks.md#execution_testing.forks.forks_from_until)

### Transition Fork Tests

When writing tests that use the `valid_at_transition_to` marker, the `fork` parameter must be typed as `TransitionFork` instead of `Fork`:

```python
import pytest

from execution_testing.forks import TransitionFork
from execution_testing.tools import Alloc, BlockchainTestFiller

@pytest.mark.valid_at_transition_to("London")
def test_something_at_transition(
    blockchain_test: BlockchainTestFiller,
    fork: TransitionFork,
    pre: Alloc,
):
    pass
```

The `TransitionFork` type represents a fork that transitions from one fork to another at a specific block number or timestamp. It provides methods not available on regular `Fork`:

- `fork.transitions_from()` — returns the fork before the transition (e.g. `Berlin`)
- `fork.transitions_to()` — returns the fork after the transition (e.g. `London`)
- `fork.fork_at(block_number=N, timestamp=T)` — returns the active fork at the given block/timestamp

Transition forks support comparison operators that compare based on the `transitions_to()` fork. For example, given a transition `Berlin -> London`:

- `BerlinToLondonAt5 >= Berlin` is `True` (the transition encompasses Berlin)
- `BerlinToLondonAt5 <= Berlin` is `False` (the transition goes beyond Berlin)
- `BerlinToLondonAt5 >= London` is `True`
- `BerlinToLondonAt5 <= London` is `True`

### The `state_test` and `blockchain_test` Test Function Arguments

The test function's signature _must_ contain exactly one of either a `state_test` or `blockchain_test` argument.

For example, for state tests:

```python
def test_access_list(state_test: StateTestFiller):
```

and for blockchain tests:

```python
def test_contract_creating_tx(
    blockchain_test: BlockchainTestFiller, fork: Fork, initcode: Initcode
):
```

The `state_test` and `blockchain_test` objects are actually wrapper classes to the `StateTest`, respectively `BlockchainTest` objects, that once called actually instantiate a new instance of these objects and fill the test case using the `evm` tool according to the pre and post states and the transactions defined within the test.

If a blockchain-type test should only generate a test fixture in the Engine format (`EngineFixture`), the `blockchain_test_engine` object can be specified. This object is a wrapper for the `BlockchainTestEngine` class.

## `StateTest` Object

The `StateTest` object represents a single test vector, and contains the
following attributes:

- `env`: Environment object which describes the global state of the blockchain
    before the test starts.
- `pre`: Pre-State containing the information of all Ethereum accounts that exist
    before any transaction is executed.
- `post`: Post-State containing the information of all Ethereum accounts that are
    created or modified after all transactions are executed.
- `txs`: All transactions to be executed during test execution.

## `BlockchainTest` Object

The `BlockchainTest` object represents a single test vector that evaluates the
Ethereum VM by attempting to append multiple blocks to the chain:

- `pre`: Pre-State containing the information of all Ethereum accounts that exist
    before any block is executed.
- `post`: Post-State containing the information of all Ethereum accounts that are
    created or modified after all blocks are executed.
- `blocks`: All blocks to be appended to the blockchain during the test.

## `BlockchainTestEngine` Object

The `BlockchainTestEngine` object has the same properties as the `BlockchainTest` but it's used to only generate a blockchain test in the Engine format.

## Pre/Post State of the Test

The `pre` and `post` states are elemental to setup and then verify the outcome
of the state test.

Both `pre` and `post` are mappings of account addresses to `account` structures (see [more info](#the-account-object)).

A single test vector can contain as many accounts in the `pre` and `post` states
as required, and they can be also filled dynamically.

`storage` of an account is a key/value dictionary, and its values are
integers within range of `[0, 2**256 - 1]`.

`txs` are the steps which transform the pre-state into the post-state and
must perform specific actions within the accounts (smart contracts) that result
in verifiable changes to the balance, nonce, and/or storage in each of them.

`post` is compared against the outcome of the client after the execution
of each transaction, and any differences are considered a failure

When designing a test, all the changes must be ideally saved into the contract's
storage to be able to verify them in the post-state.

## Test Transactions

Transactions can be crafted by sending them with specific `data` or to a
specific account, which contains the code to be executed.

Transactions can also create more accounts, by setting the `to` field to an
empty string.

Transactions can be designed to fail, and a verification must be made that the
transaction fails with the specific error that matches what is expected by the
test.

They can also contain a `TransactionReceipt` object in field `expected_receipt`
which allows checking for an exact `gas_used` value.

## Writing code for the accounts in the test

Account bytecode can be "deployed" in a test's pre-state using the `pre` pytest fixture. The @ethereum/execution-specs Python [`Opcodes`][execution_testing.vm.Opcodes] minilang can be used to help write the bytecode in a readable form.

### Using the Python Opcode Minilang

EVM bytecode for tests should be written using the Python-based minilang provided by the [`Opcodes`][execution_testing.vm.Opcodes] class. This allows you to construct bytecode using symbolic opcodes as Python objects.

#### Example: Simple Addition Contract

```python
from execution_testing.vm.opcode import Opcodes

code = (
    Opcodes.PUSH1(0x02)
    + Opcodes.PUSH1(0x03)
    + Opcodes.ADD()
    + Opcodes.PUSH1(0x00)
    + Opcodes.SSTORE()
    + Opcodes.STOP()
)

# within a test function, using the "pre" fixture
contract_address = pre.deploy_contract(code=code)
```

You add this contract to the test's pre-state using the `pre` fixture or assign this `code` to the `code` field of an account in your test's `post` state. See the [state test tutorial](./tutorials/state_transition.md) for more help.

For a full list of available opcodes and their usage, see [`Opcodes`][execution_testing.vm.Opcodes].

#### Higher-Level Constructs

For more complex control flow, you can use constructs like [`Switch`][execution_testing.tools.tools_code.generators.Switch] and [`Case`][execution_testing.tools.tools_code.generators.Case] from the `execution_testing.tools.tools_code.generators` module:

```python
from execution_testing.tools.tools_code.generators import Switch, Case
from execution_testing.vm.opcode import Opcodes as Op

code = Switch(
    cases=[
        Case(condition=Op.EQ(Op.CALLDATALOAD(0), 1), action=Op.PUSH1(0x01) + Op.STOP()),
        Case(condition=Op.EQ(Op.CALLDATALOAD(0), 2), action=Op.PUSH1(0x02) + Op.STOP()),
    ],
    default_action=Op.PUSH1(0x00) + Op.STOP(),
)
```

The `execution_testing.tools.tools_code.generators` module also defines other high-level constructs like [`While`][execution_testing.tools.tools_code.generators.While] and [`Conditional`][execution_testing.tools.tools_code.generators.Conditional].

#### Converting Bytecode to Minilang

If you have EVM bytecode (as hex or binary), you can use the [`evm_bytes` CLI tool](../library/cli/evm_bytes.md) to convert it to the EEST Python opcode minilang automatically, for example:

```console
uv run evm_bytes hex-string 0x604260005260206000F3
# ->
# Op.PUSH1[0x42] + Op.PUSH1[0x0] + Op.MSTORE + Op.PUSH1[0x20] + Op.PUSH1[0x0] + Op.RETURN
```

#### Restrictions: No Yul in Python Test Cases

As of [PR #1779](https://github.com/ethereum/execution-specs/pull/1779), the use of Yul source in Python test cases is forbidden. All new tests must use the Python opcode minilang as shown above.

## Verifying the Accounts' Post States

The state of the accounts after all blocks/transactions have been executed is
the way of verifying that the execution client actually behaves like the test
expects.

During their filling process, all tests automatically verify that the accounts
specified in their `post` property actually match what was returned by the
transition tool.

Within the `post` dictionary object, an account address can be:

- Left out of `post`: The account is not checked for absence or existence.
- `Account` object: The test expects that this account exists and also has
  properties equal to the properties specified by the `Account` object.
- `Account.NONEXISTENT` (which is `None`): The test expects that this account
  does not exist in the result returned by the transition tool, and if the
  account exists, even with nothing in it, it results in error.
  E.g. when the transaction creating a contract is expected to fail and the
  test wants to verify that the address where the contract was supposed to be
  created has no account.
  Against a live client the state is read over RPC, which cannot tell a
  missing account from one with no nonce, balance or code, so there such
  an account passes.
- `Account.EMPTY`: The test expects that this account exists with a zero
  nonce and balance, no code and no storage. A missing account results in
  error. E.g. before EIP-161 a zero-value call to an address with no account
  creates an empty one.
  Against a live client a missing account reads as empty, so it passes.

## The `Account` object

The `Account` object is used to specify the properties of an account to be
verified in the post state.

The python representation can be found in [packages/testing/src/execution_testing/test_types/account_types.py](https://github.com/ethereum/execution-specs/blob/a830dab6f130151ab9023a473b7543120aa21961/packages/testing/src/execution_testing/test_types/account_types.py).

It can verify the following properties of an account:

- `nonce`: the scalar value equal to a) the number of transactions sent by
  an Externally Owned Account, b) the amount of contracts created by a contract.
  
- `balance`: the amount of Wei (10<sup>-18</sup> Eth) the account has.  <!-- markdownlint-disable MD033 (MD033=no-inline-html) -->

- `code`: Bytecode contained by the account. To verify that an account contains
  no code, this property needs to be set to "0x" or "".

- `storage`: Storage within the account represented as a `dict` object.
  All storage keys that are expected to be set must be specified, and if a
  key is skipped, it is implied that its expected value is zero.
  Setting this property to `{}` (empty `dict`), means that all the keys in the
  account must be unset (equal to zero).

- `nonce_change`: the expected nonce relative to the pre-state, e.g.
  `nonce_change=1` for a sender of one transaction.

- `balance_change`: the expected balance relative to the pre-state. It can be
  an integer or combine integers with fee terms that are resolved against the
  block each transaction landed in: `GasFee(tx, gas=...)` for the fee the
  sender pays, `Tip(tx, gas=...)` for the priority fee the fee recipient earns,
  `BlobFee(tx, blob_gas=...)` for the blob fee and `BlockReward(tx)` for the
  block reward the fee recipient receives before the Merge (zero afterwards,
  and in state test fixtures). For example,
  `balance_change=-value - GasFee(tx, gas=gas_used)` for a sender, or
  `balance_change=Tip(tx, gas=gas_used) + BlockReward(tx)` for the fee
  recipient. Take the gas amounts from the framework's calculators, never from
  execution results.

`balance` and `balance_change` (and `nonce` and `nonce_change`) cannot be set
on the same account.

All account's properties are optional, and they can be skipped or set to `None`,
which means that no check will be performed on that specific account property.

## Verifying correctness of the new test

A well written test performs a single verification output at a time.

A verification output can be a single storage slot, the balance of an account,
or a newly created contract.

When verifying a balance, prefer `balance_change` with fee terms over an
absolute balance computed from hard-coded gas prices, so the expectation keeps
holding when fees or funding change.

The best way to verify a transaction/block execution outcome is to check its
storage.

A test can be written as a negative verification. E.g. a contract is not
created, or a transaction fails to execute or runs out of gas.

This kind of verification must be carefully crafted because it is possible to end up
having a false positive result, which means that the test passed but the
intended verification was never made.

To avoid these scenarios, it is important to have a separate verification to
check that test is effective. E.g. when a transaction is supposed to fail, it
is necessary to check that the failure error is actually the one expected by
the test.

## Failing or invalid transactions

Transactions included in a StateTest are expected to be intrinsically valid,
i.e. the account sending the transaction must have enough funds to cover the
gas costs, the max fee of the transaction must be equal or higher than the
base fee of the block, etc.

An intrinsically valid transaction can still revert during its execution.

Blocks in a BlockchainTest can contain intrinsically invalid transactions but
in this case the block is expected to be completely rejected, along with all
transactions in it, including other valid transactions.

## Parametrizing tests

Tests can be parametrized by using the `@pytest.mark.parametrize` decorator.

Example:

```python
import pytest

@pytest.mark.parametrize(
    "tx_value,expected_balance",
    [
        pytest.param(0, 0, id="zero-value"),
        pytest.param(100, 100, id="non-zero-value"),
    ],
)
def test_contract_creating_tx(
    blockchain_test: BlockchainTestFiller, fork: Fork, tx_value: int, expected_balance: int
):
```

This will run the test twice, once with `tx_value` set to `0` and `expected_balance`
set to `0`, and once with `tx_value` set to `100` and `expected_balance` set to `100`.

The `fork` fixture is automatically provided by the framework and contains the
current fork under test, and does not need to be parametrized.

Tests can also be automatically parametrized with appropriate fork covariant
values using the `with_all_*` markers listed in the
[Test Markers](./test_markers.md#fork-covariant-markers) page.

### The `extend_with_defaults` Utility

::: execution_testing.tools.utility.pytest.extend_with_defaults
