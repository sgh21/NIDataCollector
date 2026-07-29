from __future__ import annotations


class ZMotionError(RuntimeError):
    """Base exception for this package."""


class ZMotionApiError(ZMotionError):
    """A native ZMotion API call returned a non-zero error code."""

    def __init__(self, function: str, code: int) -> None:
        self.function = function
        self.code = int(code)
        description = _ERROR_DESCRIPTIONS.get(self.code)
        suffix = "" if description is None else f" ({description})"
        super().__init__(f"{function} failed with ZMotion error code {code}{suffix}")


class NotConnectedError(ZMotionError):
    """An operation requires an active controller connection."""


class ConfigurationError(ZMotionError):
    """Required controller, axis, or machine data is missing or invalid."""


class SafetyError(ZMotionError):
    """A safety precondition rejected a state-changing operation."""


_ERROR_DESCRIPTIONS = {
    2033: "expression contains an unknown name; this command may be unsupported by the controller firmware",
}
