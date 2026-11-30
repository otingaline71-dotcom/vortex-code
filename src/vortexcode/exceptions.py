"""Custom exceptions for VortexCode Agent Harness."""


class VortexException(Exception):
    """Base exception for VortexCode."""


class FormatError(VortexException):
    """Raised when the model output does not match the expected parser format."""


class FunctionCallingFormatError(FormatError):
    """Raised when function calling or tool call parsing fails."""

    def __init__(self, message: str, error_code: str = "invalid_tool_call", **extra):
        super().__init__(message)
        self.error_code = error_code
        self.extra_info = extra


class BlockedActionError(VortexException):
    """Raised when an action is blocked by ToolFilterConfig (e.g., interactive command)."""


class CommandTimeoutError(VortexException):
    """Raised when a shell or tool command exceeds execution_timeout."""


class BashSyntaxError(VortexException):
    """Raised when a shell command fails syntax validation before execution."""


class CostLimitExceededError(VortexException):
    """Raised when instance or total cost/token limits are exceeded."""


class ContextWindowExceededError(VortexException):
    """Raised when context window is exceeded."""


class ColabConnectionError(VortexException):
    """Raised when the Google Colab LLM node is unreachable or disconnected."""
