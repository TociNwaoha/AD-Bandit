class NotFound(Exception):
    pass


class Conflict(Exception):
    """The request does not fit the current state."""


class LimitExceeded(Exception):
    """A spending limit or safety rule blocks the request."""

    def __init__(self, problems: list[str]) -> None:
        super().__init__("; ".join(problems))
        self.problems = problems
