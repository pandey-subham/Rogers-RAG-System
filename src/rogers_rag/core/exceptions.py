"""Project-wide exception hierarchy."""


class RogersRagError(Exception):
    """Base class for all application errors."""


class ConfigError(RogersRagError):
    """Configuration is missing or invalid."""


class ConnectorError(RogersRagError):
    """A source system call failed after retries."""


class NotFoundError(ConnectorError):
    """The requested remote object does not exist (HTTP 404)."""


class ParseError(RogersRagError):
    """Source content could not be parsed."""
