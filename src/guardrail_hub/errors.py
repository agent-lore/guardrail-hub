"""Exception hierarchy for guardrail-hub.

Everything raised on purpose derives from ``GuardrailHubError`` so entry points
can catch one type, print a clean message, and exit non-zero.
"""

from __future__ import annotations


class GuardrailHubError(Exception):
    """Base class for all guardrail-hub errors."""


class ConfigError(GuardrailHubError):
    """The hub config file is missing, malformed, or fails validation."""


class RepoAccessError(GuardrailHubError):
    """A registered repo could not be read (missing dir, not a git repo, git failure)."""


class GitSignalled(RepoAccessError):
    """Git was ended by ``signal`` before it answered: that says nothing about the repo."""

    def __init__(self, message: str, signal: int) -> None:
        super().__init__(message)
        self.signal = signal


class KitError(GuardrailHubError):
    """The canonical kit is malformed or an installer operation cannot proceed."""


class LithosError(GuardrailHubError):
    """Lithos could not be reached, or refused a request (rendered as a badge)."""


class LithosRefusal(LithosError):
    """Lithos answered, and refused: ``code`` is its error code (``agent_not_registered``...)."""

    def __init__(self, message: str, code: str = "") -> None:
        super().__init__(message)
        self.code = code
