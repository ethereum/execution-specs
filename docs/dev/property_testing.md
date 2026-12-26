# Property Testing

The tests under `tests/` check that a client reproduces a fixed, hand-written result. The property suite in `tests_property/` checks the spec itself: it uses [Hypothesis](https://hypothesis.readthedocs.io/) to generate many inputs for a spec function and asserts a rule that must hold for all of them.

The suite runs as plain pytest and produces no fixtures, so `fill` never collects it.

## Running the Suite

```console
just test-spec-properties
just test-spec-properties --hypothesis-profile=long
just test-spec-properties tests_property/test_block_access_list.py
```

| Profile     | Examples per property | Randomized |
| ----------- | --------------------- | ---------- |
| `ci`        | 50 (default)          | no         |
| `dev`       | 200                   | yes        |
| `long`      | 5000, run by hand     | yes        |

The `ci` profile seeds each test from its id and keeps no example database, so a run draws the same inputs everywhere, each fork draws its own, a failure reproduces on every run, and Hypothesis prints a `@reproduce_failure` blob for it. Once a failure is fixed, keep its input as an `@example(...)` on the test so it stays covered. `--hypothesis-seed=N` gives every test another fixed seed, which is how to run a planted mutant against more than one set of inputs.

Pull requests run the suite at the `ci` profile. A nightly workflow runs it at the `dev` profile, whose randomized search reaches inputs the fixed `ci` examples do not.

## Writing a Property

A property is a pytest function that draws its inputs with Hypothesis and compares a spec function with an answer from somewhere else. This one is `test_memory_gas_cost` in `tests_property/test_gas.py` as a whole file, less the line that steers its search (see [Aiming at a Boundary](#aiming-at-a-boundary)):

```python
"""The spec's memory cost agrees with the framework's calculator."""

from types import ModuleType

from ethereum_types.numeric import Uint
from execution_testing.forks import Fork
from hypothesis import given

from .forks import targets
from .strategies import MAX_U64, uints


@targets("vm.gas.calculate_memory_gas_cost")
@given(size=uints(MAX_U64))
def test_memory_gas_cost(gas: ModuleType, fork: Fork, size: Uint) -> None:
    """The cost of memory of a given size matches the framework."""
    expected = fork.memory_expansion_gas_calculator()(new_bytes=int(size))
    assert gas.calculate_memory_gas_cost(size) == expected
```

- `fork` is a fork of the testing framework, and the test runs once for each one that has the function.
- `gas` is that fork's `vm.gas` module from the spec. `conftest.py` has fixtures for the modules used most, and `spec.module("...")` on the `spec` fixture loads any other.
- `targets` names the spec function the test calls, as a path inside a fork's package. At the `ci` profile the test fails if it never calls it.
- `given` draws `size` from a strategy in `tests_property/strategies.py`, which weights every number toward the values where the protocol changes its answer: zero, one, powers of two and type maxima.
- The expected value comes from the framework's calculator for the same fork, never from the spec.

```console
uv run pytest tests_property/test_gas.py -k test_memory_gas_cost
```

### Where the Expected Value Comes From

A property's expected result must come from outside the code under test. In order of preference:

- the framework's calculator for the same fork, such as `fork.memory_expansion_gas_calculator()`, `fork.transaction_intrinsic_cost_calculator()` or an opcode's `gas_cost(fork)`, compared with the spec function on random inputs; the framework's fork definitions and opcode pricing are maintained apart from `src/` and import nothing from its fork packages, though the framework does hash with `ethereum.crypto`;
- the framework's own model of an object, such as a `Transaction` whose `rlp()`, signing hash and sender the spec must reproduce;
- a protocol value from a `fork.*()` accessor; a value no accessor provides is a literal with its EIP or the Yellow Paper named beside it;
- a small reference model written from the EIP, such as the block access list model in `test_block_access_list.py`;
- a relation between two runs, such as the same result for inputs in any order, or a refund undoing a charge.

Copying the spec's formula into the test only proves the spec agrees with itself, so such tests do not belong here.

A test that checks one of the spec's own data structures against a Python model, such as the gas meter in `test_gas_meter.py` or the state tracker in `test_state_machine.py`, is a unit test of the spec rather than a property of the protocol. It follows the structure's fields and functions, so a refactor of the structure updates the test with it.

### Both Sides of a Limit

A rule about a limit is checked on both sides: the last input that passes and the first that fails. A random draw rarely lands on a limit in 50 examples, and which ones it reaches changes with the test's id, so each side is a parameter or an `@example(...)` of its own. A space small enough to list, such as the transaction type bytes, is looped over and not drawn from.

## Forks

Every test that uses the `fork` fixture runs once per fork of the testing framework (`execution_testing.forks`) that has a spec package, so a new fork is tested without edits. The spec module fixtures (`gas`, `transactions`, `blocks`, `tracker`, `bal`, ...) depend on `fork` and load that fork's package. Test ids carry the fork name, so `-k Osaka` runs one fork. The forks left out are blob-parameter-only forks not yet scheduled, whose framework schedule is for testing only, the blob schedule scenario forks, which reuse their parent's spec package, and Constantinople, which the spec folds into its fix; `test_forks.py` fails if any other spec package goes untested.

`targets`, from `tests_property/forks.py`, also sets where a test runs: on the forks that define every function it names. The marker also goes on a parameter that calls a function of its own:

```python
@targets("vm.gas.calculate_gas_extend_memory")
```

A test that needs a behavior, and not only a function, states it with `requires`, asking the framework rather than naming forks:

```python
@requires(lambda fork: fork.is_eip_enabled(2200))
```

Forks are full copies of each other, so spec names and signatures drift between them. `tests_property/spec_api.py` builds spec objects and calls spec functions the same way on every fork, and converts the framework's `Transaction` into the spec's class for that fork. A property that would need a large bridge for old forks gates on a feature instead.

An EIP-8141 frame transaction has no properties of its own yet. The properties of a transaction that makes one call leave type 6 out by name, through `FRAME_TYPES` in `spec_api.py`, and the frame opcodes are only checked to halt outside a frame transaction.

So a property does not always reach back to Frontier. Transaction admission (`test_transaction_admission.py`, `test_top_frame.py`, `test_top_level.py`) and applying a delegation run from Amsterdam on, and header validation runs from Paris on. Earlier forks have only the parts of those rules that another property checks on its own, such as the gas limit step, the base fee and the static transaction rules. The fork names in `pytest --collect-only -q tests_property/<file>` are the forks a property runs on.

## Aiming at a Boundary

A property over a function that rejects input should reach each of its rejections. Where the value that picks the branch under test rarely lands on its boundary, such as a base fee at the top of its 256-bit field, steer the search toward it with `aim_at`, which wraps Hypothesis's [`target()`](https://hypothesis.readthedocs.io/en/latest/reference/api.html#hypothesis.target):

```python
aim_at(base_fee, MAX_U256, "base fee near 2**256")
```

Hypothesis keeps the examples that land closest to the edge and mutates them further, so more of the budget goes to both sides of it. Aim at the edge of a rule (a cap, a fee, a step) and at the top of 64-bit and 256-bit fields, where an implementation that stores the value in a fixed-width integer could overflow.

## What the Suite Rejects

A test fails on every fork, with the reason, wherever its markers would let something drop out unnoticed, and `--collect-only` stops with the same reason. A parameter with a wrong marker fails on the forks the test's own markers allow:

- no fork defines a name, or the name is not a function its module defines;
- a later fork lacks a function an earlier one defines, which is how a rename shows up;
- a test, with one set of parameters, does not run on every fork from its first to the newest;
- a test has a marker and does not use the `fork` fixture, or takes `fork` and is a method of a class;
- a marker has no name, a keyword, or a condition that raises or does not answer with a bool;
- a marker is not one the suite uses, which is how a misspelled `targets` shows up;
- a test is skipped or expected to fail: by a marker, by an empty list of parameters, in its body or in a fixture. A module that skips itself fails too.

The last two hold for every test in the directory, with or without `fork`.

At the `ci` profile a test also fails if it never calls a function it names. A call from inside the spec does not count, so the test must reach the function itself.

Three things still pass quietly. A test pytest never collects, such as one whose name does not start with `test_`, is not there to fail. A function renamed only in the oldest forks of a test's range moves the test's first fork up, since nothing records where a test used to start. And a field a fork adds to one of the spec's environments starts at zero in every property until a test sets it.
