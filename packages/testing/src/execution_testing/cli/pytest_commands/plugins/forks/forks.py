"""Pytest plugin to enable fork range configuration for the test session."""

import itertools
import re
import sys
import textwrap
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from types import FunctionType
from typing import (
    Any,
    Callable,
    ClassVar,
    Dict,
    FrozenSet,
    Iterable,
    Iterator,
    List,
    Self,
    Set,
    Tuple,
    Type,
)

import pytest
from _pytest.mark.structures import ParameterSet
from pytest import Mark, Metafunc, StashKey

from execution_testing.client_clis import TransitionTool
from execution_testing.forks import (
    ALL_FORKS,
    ALL_FORKS_WITH_TRANSITIONS,
    Fork,
    ForkEIPSetAdapter,
    ForkSetAdapter,
    InvalidForkError,
    TransitionFork,
    get_deployed_forks,
    get_selected_fork_set,
    get_transition_forks,
    transition_fork_to,
)
from execution_testing.logging import (
    get_logger,
)

logger = get_logger(__name__)

# Session-scoped cache for the lazily-computed unsupported-fork set
# (see `get_unsupported_forks`).
unsupported_forks_key: StashKey[FrozenSet[Fork | TransitionFork]] = StashKey()
# Tests generation never parametrized, node id -> why.
unparametrized_key: StashKey[Dict[str, str]] = StashKey()


def pytest_addoption(parser: pytest.Parser) -> None:
    """Add command-line options to pytest."""
    fork_group = parser.getgroup(
        "Forks", "Specify the fork range to generate fixtures for"
    )
    fork_group.addoption(
        "--forks",
        action="store_true",
        dest="show_fork_help",
        default=False,
        help="Display forks supported by the test framework and exit.",
    )
    fork_group.addoption(
        "--fork",
        action="store",
        dest="single_fork",
        default="",
        help="Only fill tests for the specified fork.",
    )
    fork_group.addoption(
        "--from",
        action="store",
        dest="forks_from",
        default="",
        help="Fill tests from and including the specified fork.",
    )
    fork_group.addoption(
        "--until",
        action="store",
        dest="forks_until",
        default="",
        help="Fill tests until and including the specified fork.",
    )


@dataclass(kw_only=True)
class ForkCovariantParameter:
    """Value list for a fork covariant parameter in a given fork."""

    names: List[str]
    values: List[ParameterSet]


class ForkParametrizer:
    """A parametrizer for a test case that is parametrized by the fork."""

    fork: Fork | TransitionFork
    fork_covariant_parameters: List[ForkCovariantParameter] = field(
        default_factory=list
    )

    def __init__(
        self,
        fork: Fork | TransitionFork,
        marks: List[pytest.MarkDecorator | pytest.Mark] | None = None,
        fork_covariant_parameters: List[ForkCovariantParameter] | None = None,
    ):
        """
        Initialize a new fork parametrizer object for a given fork.

        Args:
          fork: The fork for which the test cases will be parametrized.
          marks: A list of pytest marks to apply to all the test cases
                 parametrized by the fork.
          fork_covariant_parameters: A list of fork covariant parameters
                                     for the test case, for unit testing
                                     purposes only.

        """
        if marks is None:
            marks = []
        self.fork_covariant_parameters = [
            ForkCovariantParameter(
                names=["fork"],
                values=[
                    pytest.param(
                        fork,
                        marks=marks,
                    )
                ],
            )
        ]
        if fork_covariant_parameters is not None:
            self.fork_covariant_parameters.extend(fork_covariant_parameters)
        self.fork = fork

    @property
    def argnames(self) -> List[str]:
        """Return the parameter names for the test case."""
        argnames = []
        for p in self.fork_covariant_parameters:
            argnames.extend(p.names)
        return argnames

    @property
    def argvalues(self) -> List[ParameterSet]:
        """Return the parameter values for the test case."""
        parameter_set_combinations = itertools.product(
            # Add the values for each parameter, all of them are lists of at
            # least one element.
            *[p.values for p in self.fork_covariant_parameters],
        )

        parameter_set_list: List[ParameterSet] = []
        for parameter_set_combination in parameter_set_combinations:
            params: List[Any] = []
            marks: List[pytest.Mark | pytest.MarkDecorator] = []
            test_id: str | None = None
            for p in parameter_set_combination:
                assert isinstance(p, ParameterSet)
                params.extend(p.values)
                if p.marks:
                    marks.extend(p.marks)
                if p.id:
                    if test_id is None:
                        test_id = f"fork_{self.fork.name()}-{p.id}"
                    else:
                        test_id = f"{test_id}-{p.id}"
            parameter_set_list.append(
                pytest.param(*params, marks=marks, id=test_id)
            )

        return parameter_set_list


class CovariantDescriptor:
    """
    A descriptor for a parameter that is covariant with the fork: the
    parametrized values change depending on the fork.
    """

    argnames: List[str] = []
    fn: Callable[[Fork | TransitionFork], List[Any] | Iterable[Any]] | None = (
        None
    )

    selector: Callable[..., bool] | None = None
    marks: (
        None
        | pytest.Mark
        | pytest.MarkDecorator
        | List[pytest.Mark | pytest.MarkDecorator]
    ) = None

    def __init__(
        self,
        argnames: List[str] | str,
        fn: Callable[[Fork | TransitionFork], List[Any] | Iterable[Any]]
        | None = None,
        *,
        selector: Callable[..., bool] | None = None,
        marks: None
        | pytest.Mark
        | pytest.MarkDecorator
        | List[pytest.Mark | pytest.MarkDecorator] = None,
    ):
        """
        Initialize a new covariant descriptor.

        Args:
          argnames: The names of the parameters that are covariant with the
                    fork.
          fn: A function that takes the fork as the single parameter and
              returns the values for the parameter for each fork.
          selector: A function that filters the values for the parameter.
          marks: A list of pytest marks to apply to the test cases
                 parametrized by the parameter.

        """
        self.argnames = (
            [argname.strip() for argname in argnames.split(",")]
            if isinstance(argnames, str)
            else argnames
        )
        self.fn = fn
        self.selector = selector
        self.marks = marks

    def process_value(
        self,
        parameters_values: Any | List[Any] | Tuple[Any] | ParameterSet,
    ) -> ParameterSet | None:
        """
        Process a value for a covariant parameter.

        The `selector` is applied to parameters_values in order to filter them.
        """
        if isinstance(parameters_values, ParameterSet):
            return parameters_values

        if len(self.argnames) == 1:
            # Wrap values that are meant for a single parameter in a list
            parameters_values = [parameters_values]
        marks = self.marks
        if self.selector is None or self.selector(
            *parameters_values[: self.selector.__code__.co_argcount]
        ):
            if isinstance(marks, FunctionType):
                marks = marks(*parameters_values[: marks.__code__.co_argcount])
            assert not isinstance(marks, FunctionType), (
                "marks must be a list or None"
            )
            if marks is None:
                marks = []
            elif not isinstance(marks, list):
                marks = [marks]

            return pytest.param(*parameters_values, marks=marks)

        return None

    def process_values(self, values: Iterable[Any]) -> List[ParameterSet]:
        """
        Filter the values for the covariant parameter.

        I.e. if the marker has an argument, the argument is interpreted as a
        lambda function that filters the values.
        """
        processed_values: List[ParameterSet] = []
        for value in values:
            processed_value = self.process_value(value)
            if processed_value is not None:
                processed_values.append(processed_value)
        return processed_values

    def add_values(self, fork_parametrizer: ForkParametrizer) -> None:
        """Add the values for the covariant parameter to the parametrizer."""
        if self.fn is None:
            return
        fork = fork_parametrizer.fork
        values = self.fn(fork)
        values = self.process_values(values)
        assert len(values) > 0
        fork_parametrizer.fork_covariant_parameters.append(
            ForkCovariantParameter(names=self.argnames, values=values)
        )


class CovariantDecorator(CovariantDescriptor):
    """
    A marker used to parametrize a function by a covariant parameter with the
    values returned by a fork method.

    The decorator must be subclassed with the appropriate class variables
    before initialization.

    Attributes:
      marker_name: Name of the marker.
      description: Description of the marker.
      fork_attribute_name: Name of the method to call on the fork to
                           get the values.
      marker_parameter_names: Names of the parameters to be parametrized
                              in the test function.
      indirect: Whether the parameters should be passed through fixtures
                (indirect parametrization).

    """

    marker_name: ClassVar[str]
    description: ClassVar[str]
    fork_attribute_name: ClassVar[str]
    marker_parameter_names: ClassVar[List[str]]
    indirect: ClassVar[bool]

    def __init__(self, metafunc: Metafunc):
        """
        Initialize the covariant decorator.

        The decorator must already be subclassed with the appropriate class
        variables before initialization.

        Args:
            metafunc: The metafunc object that pytest uses when generating
                tests.

        """
        self.metafunc = metafunc

        m = metafunc.definition.iter_markers(self.marker_name)
        if m is None:
            return
        marker_list = list(m)
        assert len(marker_list) <= 1, (
            f"Multiple markers {self.marker_name} found"
        )
        if len(marker_list) == 0:
            return
        marker = marker_list[0]

        assert marker is not None
        assert len(marker.args) == 0, "Only keyword arguments are supported"

        kwargs = dict(marker.kwargs)

        selector = kwargs.pop("selector", lambda _: True)
        assert isinstance(selector, FunctionType), (
            "selector must be a function"
        )

        marks = kwargs.pop("marks", None)

        if len(kwargs) > 0:
            raise ValueError(
                f"Unknown arguments to {self.marker_name}: {kwargs}"
            )

        def fn(fork: Fork | TransitionFork) -> List[Any]:
            if fork.is_transition_fork:
                raise ValueError(f"Transition forks are not supported: {fork}")
            return getattr(fork, self.fork_attribute_name)()

        super().__init__(
            argnames=self.marker_parameter_names,
            fn=fn,
            selector=selector,
            marks=marks,
        )


def covariant_decorator(
    *,
    marker_name: str,
    description: str,
    fork_attribute_name: str,
    argnames: List[str],
    indirect: bool = False,
) -> Type[CovariantDecorator]:
    """Generate a new covariant decorator subclass."""
    return type(
        marker_name,
        (CovariantDecorator,),
        {
            "marker_name": marker_name,
            "description": description,
            "fork_attribute_name": fork_attribute_name,
            "marker_parameter_names": argnames,
            "indirect": indirect,
        },
    )


fork_covariant_decorators: List[Type[CovariantDecorator]] = [
    covariant_decorator(
        marker_name="with_all_tx_types",
        description=(
            "marks a test to be parametrized for all tx types at parameter "
            "named tx_type of type int"
        ),
        fork_attribute_name="tx_types",
        argnames=["tx_type"],
    ),
    covariant_decorator(
        marker_name="with_all_contract_creating_tx_types",
        description=(
            "marks a test to be parametrized for all tx types that can "
            "create a contract at parameter named tx_type of type int"
        ),
        fork_attribute_name="contract_creating_tx_types",
        argnames=["tx_type"],
    ),
    covariant_decorator(
        marker_name="with_all_typed_transactions",
        description=(
            "marks a test to be parametrized with default typed "
            "transactions named typed_transaction"
        ),
        fork_attribute_name="tx_types",
        argnames=["typed_transaction"],
        # indirect means the values from `tx_types` will be passed to the
        # `typed_transaction` fixture which will then be used in the test
        indirect=True,
    ),
    covariant_decorator(
        marker_name="with_all_precompiles",
        description=(
            "marks a test to be parametrized for all precompiles at "
            "parameter named precompile of type int"
        ),
        fork_attribute_name="precompiles",
        argnames=["precompile"],
    ),
    covariant_decorator(
        marker_name="with_all_protocol_verifiers",
        description=(
            "marks a test to be parametrized for all protocol verifiers at "
            "parameter named protocol_verifier of type Address"
        ),
        fork_attribute_name="protocol_verifiers",
        argnames=["protocol_verifier"],
    ),
    covariant_decorator(
        marker_name="with_all_frame_modes",
        description=(
            "marks a test to be parametrized for all frame modes at "
            "parameter named frame_mode of type FrameMode"
        ),
        fork_attribute_name="frame_modes",
        argnames=["frame_mode"],
    ),
    covariant_decorator(
        marker_name="with_all_delegation_designations",
        description=(
            "marks a test to be parametrized for all delegation designations "
            "at parameter named delegation_designation of type "
            "DelegationDesignation"
        ),
        fork_attribute_name="delegation_designations",
        argnames=["delegation_designation"],
    ),
    covariant_decorator(
        marker_name="with_all_call_opcodes",
        description=(
            "marks a test to be parametrized for all *CALL opcodes at "
            "parameter named call_opcode"
        ),
        fork_attribute_name="call_opcodes",
        argnames=["call_opcode"],
    ),
    covariant_decorator(
        marker_name="with_all_create_opcodes",
        description=(
            "marks a test to be parametrized for all *CREATE* opcodes at "
            "parameter named create_opcode"
        ),
        fork_attribute_name="create_opcodes",
        argnames=["create_opcode"],
    ),
    covariant_decorator(
        marker_name="with_all_system_contracts",
        description=(
            "marks a test to be parametrized for all system contracts at "
            "parameter named system_contract of type int"
        ),
        fork_attribute_name="system_contracts",
        argnames=["system_contract"],
    ),
    covariant_decorator(
        marker_name="with_all_system_contract_request_types",
        description=(
            "marks a test to be parametrized for all request types "
            "triggered through a system contract at parameter named "
            "request_class of type Type[SystemContractRequest]"
        ),
        fork_attribute_name="system_contract_request_types",
        argnames=["request_class"],
    ),
    covariant_decorator(
        marker_name="with_all_refund_types",
        description=(
            "marks a test to be parametrized for all refund types at "
            "parameter named refund_type"
        ),
        fork_attribute_name="refund_types",
        argnames=["refund_type"],
    ),
]


def pytest_configure(config: pytest.Config) -> None:
    """
    Register the plugin's custom markers and process command-line options.

    Custom marker registration:
    https://docs.pytest.org/en/7.1.x/how-to/
    writing_plugins.html#registering-custom-markers
    """
    config.addinivalue_line(
        "markers",
        (
            "valid_at_transition_to(fork, subsequent_forks: bool = False, "
            "until: str | None = None): specifies a test case is only valid "
            "at the specified fork transition boundaries"
        ),
    )
    config.addinivalue_line(
        "markers",
        "valid_from(fork): specifies from which fork a test case is valid",
    )
    config.addinivalue_line(
        "markers",
        (
            "valid_until(fork): specifies until which fork a test "
            "case is valid (inclusive)"
        ),
    )
    config.addinivalue_line(
        "markers",
        (
            "valid_before(fork_or_eip): specifies the fork or EIP "
            "before which a test case is valid (exclusive)"
        ),
    )
    config.addinivalue_line(
        "markers",
        "valid_at(fork): specifies at which fork a test case is valid",
    )
    config.addinivalue_line(
        "markers",
        (
            "parametrize_by_fork(names, values_fn): parametrize a test case "
            "by fork using the specified names and values returned by the "
            "function values_fn(fork)"
        ),
    )
    config.addinivalue_line(
        "markers",
        (
            "filter_combinations(predicate, *, reason): deselect "
            "parametrized test cases whose parameter combination does not "
            "satisfy predicate. The predicate receives parameter values as "
            "keyword arguments and must return True to keep the "
            "combination. *reason* is a short human-readable explanation "
            "shown in verbose collection output."
        ),
    )
    for d in fork_covariant_decorators:
        config.addinivalue_line("markers", f"{d.marker_name}: {d.description}")

    available_forks_help = textwrap.dedent(
        f"""\
        Available forks:
        {", ".join(fork.name() for fork in ALL_FORKS)}
        """
    )
    available_forks_help += textwrap.dedent(
        f"""\
        Available transition forks:
        {", ".join([fork.name() for fork in get_transition_forks()])}
        """
    )

    def get_fork_option(
        config: pytest.Config, option_name: str, parameter_name: str
    ) -> Set[Fork]:
        """Post-process get option to allow for external fork conditions."""
        config_str = config.getoption(option_name)
        try:
            return ForkSetAdapter.validate_python(config_str)
        except InvalidForkError:
            print(
                f"Error: Unsupported fork provided to {parameter_name}:",
                config_str,
                "\n",
                file=sys.stderr,
            )
            print(available_forks_help, file=sys.stderr)
            pytest.exit(
                "Invalid command-line options.",
                returncode=pytest.ExitCode.USAGE_ERROR,
            )

    single_fork = get_fork_option(config, "single_fork", "--fork")
    forks_from = get_fork_option(config, "forks_from", "--from")
    forks_until = get_fork_option(config, "forks_until", "--until")
    show_fork_help = config.getoption("show_fork_help")

    dev_forks_help = textwrap.dedent(
        "To run tests for a fork under active development, it must be "
        "specified explicitly via --until=FORK.\n"
        "Tests are only run for deployed mainnet forks by default, i.e., "
        f"until {get_deployed_forks()[-1].name()}.\n"
    )
    if show_fork_help:
        print(available_forks_help)
        print(dev_forks_help)
        pytest.exit("After displaying help.", returncode=0)

    if single_fork and (forks_from or forks_until):
        print(
            "Error: --fork cannot be used in combination "
            "with --from or --until",
            file=sys.stderr,
        )
        pytest.exit(
            "Invalid command-line options.",
            returncode=pytest.ExitCode.USAGE_ERROR,
        )

    transition_forks = not getattr(config, "skip_transition_forks", False)

    selected_fork_set = get_selected_fork_set(
        single_fork=single_fork,
        forks_from=forks_from,
        forks_until=forks_until,
        transition_forks=transition_forks,
    )
    if (
        getattr(config, "single_fork_mode", False)
        and len(selected_fork_set) != 1
    ):
        fork_count = len(selected_fork_set)
        pytest.exit(
            f"""
            Expected exactly one fork to be specified, got {fork_count}
            ({selected_fork_set}).
            Make sure to specify exactly one fork using the --fork
            command line argument.
            """,
            returncode=pytest.ExitCode.USAGE_ERROR,
        )
    config.selected_fork_set = selected_fork_set  # type: ignore

    if not selected_fork_set:
        print(
            f"Error: --from {','.join(fork.name() for fork in forks_from)} "
            f"--until {','.join(fork.name() for fork in forks_until)} "
            "creates an empty fork range.",
            file=sys.stderr,
        )
        pytest.exit(
            "Command-line options produce empty fork range.",
            returncode=pytest.ExitCode.USAGE_ERROR,
        )


def get_unsupported_forks(
    config: pytest.Config,
) -> FrozenSet[Fork | TransitionFork]:
    """
    Return the selected forks not supported by the configured t8n tool.

    The result is computed once and cached in ``config.stash``. Computation is
    deferred out of ``pytest_configure`` (where it previously lived) so that
    the ``ethereum`` package, imported when the t8n tool is queried, is only
    imported after pytest-cov has started the xdist worker's coverage session.
    Importing it earlier left it "previously imported, but not measured".
    """
    cached = config.stash.get(unsupported_forks_key, None)
    if cached is not None:
        return cached

    selected_fork_set: Set[Fork | TransitionFork] = config.selected_fork_set  # type: ignore[attr-defined]
    t8n: TransitionTool | None = getattr(config, "t8n", None)
    if t8n is None:
        unsupported_forks: FrozenSet[Fork | TransitionFork] = frozenset()
    else:
        unsupported_forks = frozenset(
            fork
            for fork in selected_fork_set
            if not t8n.is_fork_supported(fork.transitions_from())
            or not t8n.is_fork_supported(fork.transitions_to())
        )
        logger.debug(f"List of unsupported forks: {list(unsupported_forks)}")

    config.stash[unsupported_forks_key] = unsupported_forks
    return unsupported_forks


@pytest.hookimpl(trylast=True)
def pytest_report_header(config: pytest.Config, start_path: Any) -> List[str]:
    """Pytest hook called to obtain the report header."""
    del start_path

    bold = "\033[1m"
    warning = "\033[93m"
    reset = "\033[39;49m"
    selected_fork_set: Set[Fork | TransitionFork] = config.selected_fork_set  # type: ignore[attr-defined]
    header = [
        (
            bold
            + "Generating fixtures for: "
            + ", ".join([f.name() for f in sorted(selected_fork_set)])
            + reset
        ),
    ]
    unsupported_forks = get_unsupported_forks(config)
    if unsupported_forks:
        t8n_name = config.t8n.__class__.__name__  # type: ignore[attr-defined]
        excluded = ", ".join(f.name() for f in sorted(unsupported_forks))
        header += [
            (
                bold
                + warning
                + f"Unsupported forks excluded from {t8n_name}: "
                + excluded
                + "."
                + reset
            )
        ]
    if all(fork.is_deployed() for fork in selected_fork_set):
        header += [
            (
                bold
                + warning
                + "Only generating fixtures with stable/deployed forks: "
                "Specify an upcoming fork via --until=fork to "
                "add forks under development." + reset
            )
        ]
    return header


@pytest.fixture(autouse=True)
def fork(request: pytest.FixtureRequest) -> None:
    """Parametrize test cases by fork."""
    pass


@pytest.fixture(scope="session")
def session_fork(
    request: pytest.FixtureRequest,
) -> Fork | TransitionFork | None:
    """
    Session-wide fork object used if the plugin is configured in single-fork
    mode.
    """
    if (
        hasattr(request.config, "single_fork_mode")
        and request.config.single_fork_mode
    ):
        return list(request.config.selected_fork_set)[0]  # type: ignore
    raise AssertionError(
        "Plugin used `session_fork` fixture without the correct "
        "configuration (single_fork_mode)."
    )


ALL_VALIDITY_MARKERS: Dict[str, "Type[ValidityMarker]"] = {}
MARKER_NAME_REGEX = re.compile(r"(?<!^)(?=[A-Z])")


@dataclass(kw_only=True)
class ValidityMarker(ABC):
    """
    Abstract class to represent any fork validity marker.

    Subclassing this class allows for the creation of new validity markers.

    Instantiation must be done per test function, and the `process` method must
    be called to process the fork arguments.

    When subclassing, the following optional parameters can be set:
    - marker_name: Name of the marker, if not set, the class name is
                   converted to underscore.
    - mutually_exclusive: List of other marker types incompatible
                          with this one.
    - flag: Whether the marker is a flag and should always be included.
    """

    marker_name: ClassVar[str]
    mutually_exclusive: ClassVar[List[Type["ValidityMarker"]]]
    flag: ClassVar[bool]

    mark: Mark | None

    class ValidityMarkerCombinationError(Exception):
        """
        Combination of two validity markers generates an empty fork range.
        """

        pass

    def __init_subclass__(
        cls,
        marker_name: str | None = None,
        mutually_exclusive: List[Type["ValidityMarker"]] | None = None,
        flag: bool = False,
        **kwargs: Any,
    ) -> None:
        """Register the validity marker subclass."""
        super().__init_subclass__(**kwargs)
        if marker_name is None:
            # Use the class name converted to underscore:
            # https://stackoverflow.com/a/1176023
            marker_name = MARKER_NAME_REGEX.sub("_", cls.__name__).lower()
        cls.marker_name = marker_name
        cls.mutually_exclusive = (
            mutually_exclusive if mutually_exclusive else []
        )
        cls.flag = flag
        if marker_name in ALL_VALIDITY_MARKERS:
            raise ValueError(f"Duplicate validity marker class: {cls}")
        ALL_VALIDITY_MARKERS[marker_name] = cls

    def __post_init__(self) -> None:
        """Post-initialize the validity marker."""
        if self.flag:
            return
        if self.mark is None:
            raise Exception(f"Marker error '{self.marker_name}'")
        if len(self.mark.args) == 0:
            raise Exception(
                f"Missing fork argument with '{self.marker_name}' marker"
            )

    def process_fork_arguments(
        self, *fork_args: str
    ) -> Set[Fork | TransitionFork]:
        """Process the fork arguments."""
        fork_eips_set = ForkEIPSetAdapter.validate_python(fork_args)
        if len(fork_eips_set) != len(fork_args):
            raise Exception(
                f"Duplicate argument specified in '{self.marker_name}'"
            )
        forks_set: Set[Fork | TransitionFork] = set()
        for fork_eip in fork_eips_set:
            if fork_eip.is_transition_fork:
                forks_set.add(fork_eip)
            else:
                if not fork_eip.is_eip():
                    forks_set.add(fork_eip)
                else:
                    forks_set |= fork_eip.enabling_forks()
        return forks_set

    @staticmethod
    def get_all_validity_markers(
        markers: Iterator[pytest.Mark],
    ) -> List["ValidityMarker"]:
        """Get all the validity markers applied to the test function."""
        markers_dict: Dict[str, ValidityMarker] = {}
        for marker in markers:
            for marker_name in ALL_VALIDITY_MARKERS:
                if marker.name == marker_name:
                    cls = ALL_VALIDITY_MARKERS[marker.name]
                    new_marker = cls(mark=marker)
                    try:
                        existing_marker = markers_dict[marker_name]
                    except KeyError:
                        markers_dict[marker_name] = new_marker
                    else:
                        existing_marker.update(new_marker)

        for cls in ALL_VALIDITY_MARKERS.values():
            if cls.flag and cls.marker_name not in markers_dict:
                markers_dict[cls.marker_name] = cls(mark=None)

        for marker_name, validity_marker in markers_dict.items():
            for incompatible_marker in validity_marker.mutually_exclusive:
                if incompatible_marker.marker_name in markers_dict:
                    raise Exception(
                        f"The markers '{incompatible_marker.marker_name}' and "
                        f"'{marker_name}' can't be combined. "
                    )
        return list(markers_dict.values())

    @staticmethod
    def get_test_fork_set(
        validity_markers: List["ValidityMarker"],
    ) -> Set[Fork | TransitionFork]:
        """
        Get the set of forks where a test is valid from the validity markers
        and filters.
        """
        test_fork_set: Set[Fork | TransitionFork] = set()
        if not len(
            [
                validity_marker
                for validity_marker in validity_markers
                if not validity_marker.flag
            ]
        ):
            # Limit to non-transition forks if no validity markers were applied
            test_fork_set |= set(ALL_FORKS)
        else:
            # Start with all forks and transitions if any validity markers were
            # applied
            test_fork_set |= set(ALL_FORKS_WITH_TRANSITIONS)

        for v in validity_markers:
            # Apply the validity markers to the test function if applicable
            test_fork_set = v.process(test_fork_set)

        return test_fork_set

    @staticmethod
    def get_test_fork_set_from_markers(
        markers: Iterator[pytest.Mark],
    ) -> Set[Fork | TransitionFork]:
        """
        Get the set of forks where a test is valid using the markers applied to
        the test.
        """
        return ValidityMarker.get_test_fork_set(
            ValidityMarker.get_all_validity_markers(markers)
        )

    @staticmethod
    def get_test_fork_set_from_metafunc(
        metafunc: Metafunc,
    ) -> Set[Fork | TransitionFork]:
        """
        Get the set of forks where a test is valid using its pytest
        meta-function.
        """
        return ValidityMarker.get_test_fork_set_from_markers(
            metafunc.definition.iter_markers()
        )

    @staticmethod
    def is_validity_or_filter_marker(name: str) -> bool:
        """Check if a marker is a validity or filter marker."""
        return name in ALL_VALIDITY_MARKERS

    def process(
        self, forks: Set[Fork | TransitionFork]
    ) -> Set[Fork | TransitionFork]:
        """Process the fork arguments."""
        if self.mark is None:
            fork_set = self._process_with_marker_args()
        else:
            fork_set = self._process_with_marker_args(
                *self.mark.args, **self.mark.kwargs
            )
        if self.flag:
            return forks - fork_set
        if not fork_set:
            # Test is marked for an EIP that is not yet enabled in any
            # fork.
            return fork_set
        resulting_set = forks & fork_set
        if not resulting_set:
            raise ValidityMarker.ValidityMarkerCombinationError()
        return resulting_set

    @abstractmethod
    def _process_with_marker_args(
        self, *args: Any, **kwargs: Any
    ) -> Set[Fork | TransitionFork]:
        """
        Process the fork arguments as specified for the marker.

        Method must be implemented by the subclass.

        If the validity marker is of flag type, the returned forks will be
        subtracted from the fork set, otherwise the returned forks will be
        intersected with the current set.
        """
        pass

    def update(self, other: Self) -> None:
        """
        Update `self` to be the more strict of `self` or `other`.

        For example:

        >>> first = ValidFrom("Frontier")
        >>> second = ValidFrom("Osaka")
        >>> first.update(second)
        >>> print(first)
        ValidFrom("Osaka")

        If `self` cannot be updated (no merging is possible/implemented),
        raises an exception.
        """
        del other
        raise Exception(
            f"Too many '{self.marker_name}' markers applied to test"
        )


class ValidFrom(ValidityMarker):
    """
    Marker used to specify the fork from which the test is valid. The test will
    not be filled for forks before the specified fork.

    ```python
    import pytest

    from execution_testing import  Alloc, StateTestFiller

    @pytest.mark.valid_from("London")
    def test_something_only_valid_after_london(
        state_test: StateTestFiller,
        pre: Alloc
    ):
        pass
    ```

    In this example, the test will only be filled for the London fork and
    after, e.g. London, Paris, Shanghai, Cancun, etc.
    """

    def _process_with_marker_args(
        self, *fork_args: str
    ) -> Set[Fork | TransitionFork]:
        """Process the fork arguments."""
        forks: Set[Fork | TransitionFork] = self.process_fork_arguments(
            *fork_args
        )
        resulting_set: Set[Fork | TransitionFork] = set()
        for fork in forks:
            resulting_set |= {f for f in ALL_FORKS if f >= fork}
        return resulting_set

    def update(self, other: Self) -> None:
        """Replace `self` with `other` if `other` is more restrictive."""
        if self.mark is None:
            self.mark = other.mark
            return

        if other.mark is None:
            return

        ours = len(self._process_with_marker_args(*self.mark.args))
        theirs = len(other._process_with_marker_args(*other.mark.args))

        if theirs < ours:
            self.mark = other.mark


class ValidUntil(ValidityMarker):
    """
    Marker to specify the fork until which the test is valid. The test will not
    be filled for forks after the specified fork.

    ```python
    import pytest

    from execution_testing import  Alloc, StateTestFiller

    @pytest.mark.valid_until("London")
    def test_something_only_valid_until_london(
        state_test: StateTestFiller,
        pre: Alloc
    ):
        pass
    ```

    In this example, the test will only be filled for the London fork and
    before, e.g. London, Berlin, Istanbul, etc.
    """

    def _process_with_marker_args(
        self, *fork_args: str
    ) -> Set[Fork | TransitionFork]:
        """Process the fork arguments."""
        forks: Set[Fork | TransitionFork] = self.process_fork_arguments(
            *fork_args
        )
        resulting_set: Set[Fork | TransitionFork] = set()
        for fork in forks:
            resulting_set |= {f for f in ALL_FORKS if f <= fork}
        return resulting_set


class ValidBefore(ValidityMarker, mutually_exclusive=[ValidUntil]):
    """
    Marker to specify the fork or EIP before which the test is valid.

    The test will be filled for all forks strictly before the specified
    fork — the fork itself is **excluded**.

    ``valid_before`` vs ``valid_until``:

    - ``valid_until("Prague")`` — inclusive: runs *through* Prague.
    - ``valid_before("EIP7825")`` — exclusive: runs up to but *not at*
      the point where EIP-7825 activates.

    ```python
    import pytest

    from execution_testing import  Alloc, StateTestFiller

    @pytest.mark.valid_before("EIP7825")
    def test_something_only_valid_before_eip7825(
        state_test: StateTestFiller,
        pre: Alloc
    ):
        pass
    ```

    In this example, the test will only be filled for forks where
    EIP-7825 is not yet active.
    """

    def _process_with_marker_args(
        self, *fork_args: str
    ) -> Set[Fork | TransitionFork]:
        """Process the fork arguments."""
        forks: Set[Fork | TransitionFork] = self.process_fork_arguments(
            *fork_args
        )
        resulting_set: Set[Fork | TransitionFork] = set()
        for fork in forks:
            resulting_set |= {f for f in ALL_FORKS if f < fork}
        return resulting_set


class ValidAt(ValidityMarker):
    """
    Marker to specify each fork individually for which the test is valid.

    ```python
    import pytest

    from execution_testing import  Alloc, StateTestFiller

    @pytest.mark.valid_at("London", "Cancun")
    def test_something_only_valid_at_london_and_cancun(
        state_test: StateTestFiller,
        pre: Alloc
    ):
        pass
    ```

    In this example, the test will only be filled for the London and Cancun
    forks.
    """

    def _process_with_marker_args(
        self, *fork_args: str
    ) -> Set[Fork | TransitionFork]:
        """Process the fork arguments."""
        return self.process_fork_arguments(*fork_args)


class ValidAtTransitionTo(
    ValidityMarker,
    mutually_exclusive=[ValidAt, ValidFrom, ValidUntil, ValidBefore],
):
    """
    Marker to specify that a test is only meant to be filled at the transition
    to the specified fork.

    The test usually starts at the fork prior to the specified fork at genesis
    and at block 5 (for pre-merge forks) or at timestamp 15,000 (for post-merge
    forks) the fork transition occurs.

    ```python
    import pytest

    from execution_testing import  Alloc, BlockchainTestFiller

    @pytest.mark.valid_at_transition_to("London")
    def test_something_that_happens_during_the_fork_transition_to_london(
        blockchain_test: BlockchainTestFiller,
        pre: Alloc
    ):
        pass
    ```

    In this example, the test will only be filled for the fork that transitions
    to London at block number 5, `BerlinToLondonAt5`, and no other forks.

    To see or add a new transition fork, see the
    `execution_testing.forks.forks.transition` module.

    Note that the test uses a `BlockchainTestFiller` fixture instead of a
    `StateTestFiller`, as the transition forks are used to test changes
    throughout the blockchain progression, and not just the state change of a
    single transaction.

    This marker also accepts the following keyword arguments:

    - `subsequent_transitions`: Force the test to also fill for subsequent fork
    transitions.
    - `until`: Implies `subsequent_transitions` and puts a limit
    on which transition fork will the test filling will be limited to.

    For example:
    ```python
    @pytest.mark.valid_at_transition_to("Cancun", subsequent_transitions=True)
    ```

    produces tests on `ShanghaiToCancunAtTime15k` and
    `CancunToPragueAtTime15k`, and any transition fork after that.

    And:
    ```python
    @pytest.mark.valid_at_transition_to("Cancun",
    subsequent_transitions=True, until="Prague")
    ```

    produces tests on `ShanghaiToCancunAtTime15k` and
    `CancunToPragueAtTime15k`, but no forks after Prague.
    """

    def _process_with_marker_args(
        self,
        *fork_args: str,
        subsequent_forks: bool = False,
        until: str | None = None,
    ) -> Set[Fork | TransitionFork]:
        """Process the fork arguments."""
        forks: Set[Fork | TransitionFork] = self.process_fork_arguments(
            *fork_args
        )
        until_forks: Set[Fork | TransitionFork] | None = (
            None if until is None else self.process_fork_arguments(until)
        )
        if len(forks) == 0:
            raise Exception(
                "Missing fork argument with 'valid_at_transition_to' marker."
            )

        if len(forks) > 1:
            raise Exception(
                "Too many forks specified to 'valid_at_transition_to' marker."
            )

        resulting_set: Set[Fork | TransitionFork] = set()
        for fork in forks:
            resulting_set |= transition_fork_to(fork)
            if subsequent_forks:
                for transition_forks in (
                    transition_fork_to(f) for f in ALL_FORKS if f > fork
                ):
                    for transition_fork in transition_forks:
                        if transition_fork and (
                            until_forks is None
                            or any(
                                transition_fork <= until_fork
                                for until_fork in until_forks
                            )
                        ):
                            resulting_set.add(transition_fork)
        return resulting_set


class ValidForBPOForks(
    ValidityMarker, marker_name="valid_for_bpo_forks", flag=True
):
    """
    Marker to specify that a test is valid for BPO forks.

    ```python
    import pytest

    from execution_testing import  Alloc, BlockchainTestFiller

    @pytest.mark.valid_for_bpo_forks()
    def test_something_in_a_bpo_fork(
        blockchain_test: BlockchainTestFiller,
        pre: Alloc
    ):
        pass
    ```
    """

    def _process_with_marker_args(self) -> Set[Fork | TransitionFork]:
        """Process the fork arguments."""
        include_bpo_forks = self.mark is not None
        if include_bpo_forks:
            return set()
        resulting_set: Set[Fork | TransitionFork] = set()
        for fork in ALL_FORKS:
            if fork.bpo_fork():
                resulting_set.add(fork)
                resulting_set |= transition_fork_to(fork)
        return resulting_set


def fork_markers(
    *, fork: Fork | TransitionFork
) -> List[pytest.MarkDecorator | pytest.Mark]:
    """Return the marks that have to be added to a test given the fork."""
    return [
        pytest.mark.fixture_subfolder(
            level=0,
            prefix=f"for_{fork.name().lower()}",
        ),
    ]


def _record_unparametrized(metafunc: Metafunc, reason: str) -> None:
    """Note a test that generation is about to drop without parametrizing."""
    stash = metafunc.config.stash.setdefault(unparametrized_key, {})
    stash[metafunc.definition.nodeid] = reason


def pytest_generate_tests(metafunc: pytest.Metafunc) -> None:
    """Pytest hook used to dynamically generate test cases."""
    test_name = metafunc.function.__name__
    try:
        test_fork_set = ValidityMarker.get_test_fork_set_from_metafunc(
            metafunc
        )
    except ValidityMarker.ValidityMarkerCombinationError:
        markers = ValidityMarker.get_all_validity_markers(
            metafunc.definition.iter_markers()
        )
        marker_names = [
            f"@pytest.mark.{marker.marker_name}" for marker in markers
        ]
        pytest.fail(
            "The test function's "
            f"'{test_name}' fork validity markers generate "
            "an empty fork range. Please check the arguments to its "
            f"markers: {', '.join(marker_names)}."
        )
    except Exception as e:
        pytest.fail(f"Error generating tests for {test_name}: {e}")

    pytest_params: List[Any]
    if not test_fork_set:
        _record_unparametrized(
            metafunc, "its markers enable it for no fork at all"
        )
        if metafunc.config.getoption("verbose") >= 2:
            pytest_params = [
                pytest.param(
                    None,
                    marks=[
                        pytest.mark.skip(
                            reason=(
                                f"{test_name} is not enabled for any fork."
                            )
                        )
                    ],
                )
            ]
            metafunc.parametrize("fork", pytest_params, scope="function")
        return

    # Get the intersection between the test's validity marker and the current
    # filling parameters.
    intersection_set: Set[Fork | TransitionFork] = (
        test_fork_set & metafunc.config.selected_fork_set  # type: ignore
    )

    if "fork" not in metafunc.fixturenames:
        return

    intersection_set -= get_unsupported_forks(metafunc.config)

    if not intersection_set:
        _record_unparametrized(
            metafunc, "no selected fork is in its validity range"
        )
        if metafunc.config.getoption("verbose") >= 2:
            pytest_params = [
                pytest.param(
                    None,
                    marks=[
                        pytest.mark.skip(
                            reason=(
                                f"{test_name} is not valid for any of the "
                                "forks specified on the command-line."
                            )
                        )
                    ],
                )
            ]
            metafunc.parametrize("fork", pytest_params, scope="function")
    else:
        pytest_params = []
        for fork in sorted(intersection_set):
            marks: List[pytest.MarkDecorator | pytest.Mark] = fork_markers(
                fork=fork,
            )
            pytest_params.append(ForkParametrizer(fork=fork, marks=marks))
        add_fork_covariant_parameters(metafunc, pytest_params)
        parametrize_fork(metafunc, pytest_params)


def get_param_level_min_valid_fork(metafunc: Metafunc) -> Fork | None:
    """
    Extract the minimum valid fork from param-level valid_from markers.

    Returns the earliest fork from any valid_from marker inside pytest.param,
    or None if no such markers exist.
    """
    min_fork: Fork | None = None

    for marker in metafunc.definition.iter_markers("parametrize"):
        if len(marker.args) < 2:
            continue

        for value in marker.args[1]:
            if not isinstance(value, ParameterSet) or not value.marks:
                continue

            for mark in value.marks:
                mark_obj = mark.mark if hasattr(mark, "mark") else mark
                if mark_obj.name == "valid_from" and mark_obj.args:
                    fork_name = mark_obj.args[0]
                    try:
                        for fork in ALL_FORKS:
                            if fork.name() == fork_name:
                                if min_fork is None or fork < min_fork:
                                    min_fork = fork
                                break
                    except (ValueError, InvalidForkError):
                        pass

    return min_fork


def add_fork_covariant_parameters(
    metafunc: Metafunc, fork_parametrizers: List[ForkParametrizer]
) -> None:
    """
    Iterate over the fork covariant descriptors and add their values to the
    test function.
    """
    # Check if any covariant markers are present
    has_covariant_markers = any(
        list(metafunc.definition.iter_markers(cd.marker_name))
        for cd in fork_covariant_decorators
    ) or any(
        marker.name == "parametrize_by_fork"
        for marker in metafunc.definition.iter_markers()
    )

    # Filter forks before any param-level valid_from to avoid covariant
    # assertion errors
    if has_covariant_markers:
        param_min_fork = get_param_level_min_valid_fork(metafunc)
        if param_min_fork:
            fork_parametrizers[:] = [
                fp for fp in fork_parametrizers if fp.fork >= param_min_fork
            ]

    # Filter out forks where blob params don't change for valid_for_bpo_forks
    if list(metafunc.definition.iter_markers(name="valid_for_bpo_forks")):
        filtered_forks = [
            fp.fork
            for fp in fork_parametrizers
            if not blob_params_changed_at_transition(fp.fork)
        ]
        if filtered_forks:
            logger.debug(
                f"Skipping {metafunc.function.__name__} for forks with "
                f"unchanged blob params: {[f.name() for f in filtered_forks]}"
            )
        fork_parametrizers[:] = [
            fp
            for fp in fork_parametrizers
            if blob_params_changed_at_transition(fp.fork)
        ]

    for covariant_descriptor in fork_covariant_decorators:
        if list(
            metafunc.definition.iter_markers(covariant_descriptor.marker_name)
        ):
            for fork_parametrizer in fork_parametrizers:
                covariant_descriptor(metafunc=metafunc).add_values(
                    fork_parametrizer=fork_parametrizer
                )

    # Handle custom parametrize_by_fork markers
    for marker in metafunc.definition.iter_markers():
        if marker.name == "parametrize_by_fork":
            descriptor = CovariantDescriptor(
                *marker.args,
                **marker.kwargs,
            )
            for fork_parametrizer in fork_parametrizers:
                descriptor.add_values(fork_parametrizer=fork_parametrizer)


def parameters_from_fork_parametrizer_list(
    fork_parametrizers: List[ForkParametrizer],
) -> Tuple[List[str], List[ParameterSet]]:
    """Get the parameters from the fork parametrizers."""
    param_names: List[str] = []
    param_values: List[ParameterSet] = []

    for fork_parametrizer in fork_parametrizers:
        if not param_names:
            param_names = fork_parametrizer.argnames
        else:
            assert param_names == fork_parametrizer.argnames
        param_values.extend(fork_parametrizer.argvalues)

    # Remove duplicate parameters
    param_1 = 0
    while param_1 < len(param_names):
        param_2 = param_1 + 1
        while param_2 < len(param_names):
            if param_names[param_1] == param_names[param_2]:
                i = 0
                while i < len(param_values):
                    if (
                        param_values[i].values[param_1]
                        != param_values[i].values[param_2]
                    ):
                        del param_values[i]
                    else:
                        param_values[i] = pytest.param(
                            *param_values[i].values[:param_2],
                            *param_values[i].values[(param_2 + 1) :],
                            id=param_values[i].id,
                            marks=param_values[i].marks,
                        )
                        i += 1

                del param_names[param_2]
            else:
                param_2 += 1
        param_1 += 1

    return param_names, param_values


def parametrize_fork(
    metafunc: Metafunc, fork_parametrizers: List[ForkParametrizer]
) -> None:
    """Add the fork parameters to the test function."""
    param_names, param_values = parameters_from_fork_parametrizer_list(
        fork_parametrizers
    )

    # Collect all parameters that should be indirect from the decorators
    indirect = []
    for covariant_descriptor in fork_covariant_decorators:
        if (
            list(
                metafunc.definition.iter_markers(
                    covariant_descriptor.marker_name
                )
            )
            and covariant_descriptor.indirect
        ):
            # Add all argnames from this decorator to indirect list
            indirect.extend(covariant_descriptor.marker_parameter_names)

    metafunc.parametrize(
        param_names, param_values, scope="function", indirect=indirect
    )


def blob_params_changed_at_transition(fork: Fork | TransitionFork) -> bool:
    """
    Check if BPO-relevant blob parameters change at a fork transition.

    For transition forks, compares the 3 blob parameters that BPO forks modify
    between the from_fork and to_fork:

    - target_blobs_per_block
    - max_blobs_per_block
    - blob_base_fee_update_fraction

    Returns True if any parameter changed, False otherwise.

    For non-transition forks, returns True (no filtering needed).
    """
    # Check if this is a transition fork
    if not fork.is_transition_fork:
        return True

    from_fork = fork.transitions_from()
    to_fork = fork.transitions_to()

    # Compare the 3 blob parameters that BPO forks modify
    bpo_blob_params = [
        "target_blobs_per_block",
        "max_blobs_per_block",
        "blob_base_fee_update_fraction",
    ]

    for param in bpo_blob_params:
        from_method = getattr(from_fork, param, None)
        to_method = getattr(to_fork, param, None)
        if from_method is None or to_method is None:
            continue
        if from_method() != to_method():
            return True

    return False


def _get_item_params(
    item: pytest.Item,
) -> Dict[str, Any] | None:
    """Return the callspec params for a collected test item, if any."""
    if hasattr(item, "callspec"):
        return item.callspec.params
    if hasattr(item, "params"):
        return item.params
    return None


def _combination_filter_reason(
    item: pytest.Item,
    params: Dict[str, Any],
) -> str | None:
    """
    Return the rejection reason if any ``filter_combinations`` marker
    rejects *params*, otherwise ``None``.
    """
    for marker in item.iter_markers("filter_combinations"):
        if not marker.args:
            continue
        predicate = marker.args[0]
        if not callable(predicate):
            pytest.exit(
                f"filter_combinations predicate for "
                f"'{item.nodeid}' is not callable: "
                f"{predicate!r}",
                returncode=pytest.ExitCode.USAGE_ERROR,
            )
        try:
            keep = predicate(**params)
        except TypeError as e:
            pytest.exit(
                f"filter_combinations predicate for "
                f"'{item.nodeid}' cannot be called with the "
                f"item's params: {e}",
                returncode=pytest.ExitCode.USAGE_ERROR,
            )
        if not keep:
            return marker.kwargs.get(
                "reason", "rejected by filter_combinations"
            )
    return None


def pytest_collection_modifyitems(
    config: pytest.Config, items: List[pytest.Item]
) -> None:
    """
    Filter tests after parametrization.

    Two kinds of filtering are applied:

    1. **Validity markers** — param-level ``valid_from`` / ``valid_until`` /
       ``valid_before`` markers that the ``pytest_generate_tests`` hook
       cannot see.
    2. **Combination filters** — the ``filter_combinations`` marker lets
       test authors reject specific cross-parameter tuples at collection
       time instead of calling ``pytest.skip()`` at runtime.
    """
    items_to_remove = []
    deselected: List[pytest.Item] = []
    # function name -> (reason, total, deselected_count)
    filter_stats: Dict[str, Tuple[str, int, int]] = {}
    # Items share few distinct validity marker combinations, so compute the
    # fork set once per combination.
    fork_sets: Dict[Tuple[Any, ...], Set[Fork | TransitionFork]] = {}
    validity_deselected: List[pytest.Item] = []
    # function name -> deselected_count
    validity_stats: Dict[str, int] = {}

    for i, item in enumerate(items):
        params = _get_item_params(item)
        if not params:
            continue

        # --- combination filter ---
        marker = next(item.iter_markers("filter_combinations"), None)
        if marker is not None:
            fn_name = item.nodeid.split("[")[0]
            if fn_name not in filter_stats:
                reason = marker.kwargs.get(
                    "reason", "rejected by filter_combinations"
                )
                filter_stats[fn_name] = (reason, 0, 0)
            r, total, dc = filter_stats[fn_name]
            total += 1

            filter_reason = _combination_filter_reason(item, params)
            if filter_reason is not None:
                items_to_remove.append(i)
                deselected.append(item)
                dc += 1

            filter_stats[fn_name] = (r, total, dc)
            if filter_reason is not None:
                continue

        # --- validity markers ---
        fork = params.get("fork")
        if fork is None:
            continue

        markers = [
            marker
            for marker in item.iter_markers()
            if ValidityMarker.is_validity_or_filter_marker(marker.name)
        ]

        try:
            key = tuple(
                (marker.name, marker.args, tuple(marker.kwargs.items()))
                for marker in markers
            )
            valid_fork_set = fork_sets.get(key)
            if valid_fork_set is None:
                valid_fork_set = ValidityMarker.get_test_fork_set_from_markers(
                    iter(markers)
                )
                fork_sets[key] = valid_fork_set
        except Exception as e:
            pytest.exit(
                f"Error in test '{item.name}': {e}",
                returncode=pytest.ExitCode.USAGE_ERROR,
            )

        if fork not in valid_fork_set:
            items_to_remove.append(i)
            validity_deselected.append(item)
            fn_name = item.nodeid.split("[")[0]
            validity_stats[fn_name] = validity_stats.get(fn_name, 0) + 1

    # Fail if a filter_combinations predicate eliminated every case
    # for a test function — the predicate is almost certainly wrong.
    for fn_name, (reason, total, dc) in filter_stats.items():
        if total > 0 and dc == total:
            pytest.exit(
                f"filter_combinations deselected all {total} "
                f"parametrizations of {fn_name} "
                f"(reason: {reason}). "
                f"Check the predicate logic.",
                returncode=pytest.ExitCode.USAGE_ERROR,
            )

    # Rebuild in one pass since deleting by index is quadratic
    removed = set(items_to_remove)
    items[:] = [item for i, item in enumerate(items) if i not in removed]

    if deselected:
        config.hook.pytest_deselected(items=deselected)
        if config.option.verbose >= 0:
            writer = config.get_terminal_writer()
            writer.line("")
            writer.sep(
                "-",
                f"{len(deselected)} deselected by filter_combinations",
            )
            for fn_name, (reason, _, dc) in sorted(filter_stats.items()):
                if dc:
                    writer.line(f"  {fn_name}: {dc} deselected ({reason})")
            if config.option.verbose >= 2:
                for item in deselected:
                    writer.line(f"    {item.nodeid}")

    if validity_deselected:
        config.hook.pytest_deselected(items=validity_deselected)
        if config.option.verbose >= 0:
            # Fork-less items skip the check, so the tally cannot say "all".
            surviving = {item.nodeid.split("[")[0] for item in items}
            writer = config.get_terminal_writer()
            writer.line("")
            writer.sep(
                "-",
                f"{len(validity_deselected)} deselected by validity markers",
            )
            for fn_name, dc in sorted(validity_stats.items()):
                gone = "" if fn_name in surviving else " (no cases left)"
                writer.line(f"  {fn_name}: {dc} deselected{gone}")
            if config.option.verbose >= 2:
                for item in validity_deselected:
                    writer.line(f"    {item.nodeid}")

    # These never became items, so no deselection hook can carry them.
    unparametrized = config.stash.get(unparametrized_key, {})
    if unparametrized and config.option.verbose >= 0:
        writer = config.get_terminal_writer()
        writer.line("")
        writer.sep("-", f"{len(unparametrized)} not parametrized for any fork")
        if config.option.verbose >= 2:
            for nodeid, reason in sorted(unparametrized.items()):
                writer.line(f"  {nodeid}: {reason}")
