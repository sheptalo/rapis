class BuildError(Exception):
    """Raised when Rapis cannot compile the configured routes."""


class HTTPError(Exception):
    """Abort a request with an HTTP status and an optional detail message.

    For example, raise `HTTPError(404, "Item not found")` in a handler.
    The default exception handler sends the message as a JSON detail.
    """

    def __init__(self, status: int, detail: str = "") -> None:
        super().__init__(status, detail)
        self.status = status
        self.detail = detail
