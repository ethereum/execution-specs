"""Fixture consumer tool abstract class."""

import shlex
from typing import Any, ClassVar, Dict, List, Sequence, Type

from execution_testing.fixtures import FixtureConsumer, FixtureFormat

from .ethereum_cli import EthereumCLI


class FixtureFailedError(Exception):
    """The client ran the fixture and disagrees with it."""

    def __init__(
        self,
        reason: str,
        *,
        command: Sequence[str] = (),
        logs: str = "",
        rejections: List[Dict[str, Any]] | None = None,
    ):
        """
        Keep what the client said about the failure.

        `rejections` lists the blocks the client rejected, or is `None` if its
        test runner doesn't report them.
        """
        self.reason = reason
        self.rejections = rejections
        message = [reason]
        if command:
            message.append(f"Command:\n{shlex.join(command)}")
        if logs.strip():
            message.append(f"Client logs:\n{logs.strip()}")
        super().__init__("\n\n".join(message))


class FixtureConsumerTool(FixtureConsumer, EthereumCLI):
    """
    Fixture consumer tool abstract base class which should be inherited by all
    fixture consumer tool implementations.
    """

    registered_tools: List[Type["FixtureConsumerTool"]] = []
    default_tool: Type["FixtureConsumerTool"] | None = None
    client_name: ClassVar[str]
    """The client's name, as shown to the user."""

    def __init_subclass__(cls, *, fixture_formats: List[FixtureFormat]):
        """Register all subclasses of FixtureConsumerTool as possible tools."""
        FixtureConsumerTool.register_tool(cls)
        cls.fixture_formats = fixture_formats
        if "client_name" not in cls.__dict__:
            name = cls.__name__.removesuffix("FixtureConsumer")
            cls.client_name = name.lower()

    @staticmethod
    def raise_on_failure(
        results: List[Dict[str, Any]],
        fixture_name: str | None,
        *,
        command: Sequence[str] = (),
        logs: str = "",
    ) -> None:
        """Raise if any result failed; name the tests if several ran."""
        failures = [result for result in results if not result["pass"]]
        if not failures:
            return
        raise FixtureFailedError(
            "\n".join(
                ("" if fixture_name else f"{failure['name']}: ")
                + (failure.get("error") or "the client gave no reason")
                for failure in failures
            ),
            command=command,
            logs=logs,
            rejections=failures[0].get("rejections"),
        )
