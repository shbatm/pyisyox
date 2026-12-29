"""Exceptions used by the PyISYoX module."""

# FUTURE: change to xmltodict.expat.ExpatError
from xml.parsers.expat import ExpatError

XML_ERRORS = (AttributeError, KeyError, ValueError, TypeError, IndexError, ExpatError)
XML_PARSE_ERROR = "ISY Could not parse response, poorly formatted XML."


class ClientError(Exception):
    """Base error for client-level failures (HTTP non-2xx, parse errors)."""


class HTTPError(ClientError):
    """Non-2xx response after auth retries are exhausted."""

    def __init__(self, status: int, url: str) -> None:
        """Capture the failing status code and URL."""
        super().__init__(f"HTTP {status} from {url}")
        self.status = status
        self.url = url


class ISYInvalidAuthError(Exception):
    """Invalid authorization credentials provided."""


class ISYConnectionError(Exception):
    """Invalid connection parameters provided."""


class ISYNotInitializedError(Exception):
    """Invalid connection parameters provided."""


class ISYResponseParseError(Exception):
    """Error parsing a response provided by the ISY."""


class ISYResponseError(Exception):
    """Error receiving a response provided by the ISY."""


class ISYStreamDataError(Exception):
    """Invalid data in the isy event stream."""


class ISYStreamDisconnected(ISYStreamDataError):
    """The isy has disconnected."""


class ISYMaxConnections(ISYStreamDisconnected):
    """The isy has disconnected because it reached maximum connections."""
