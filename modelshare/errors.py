class ModelShareError(Exception):
    """Base class for all errors raised by this package."""


class NotFound(ModelShareError):
    """Nobody is sharing the file."""


class Cancelled(ModelShareError):
    """The download was cancelled by the caller."""
