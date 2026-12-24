"""Safe corrections produced by static tool argument models."""


class CuratedArgumentError(ValueError):
    """Use a stable reason, fixed guidance and an optional schema-relative path.

    Path segments must be declared field names from source code or array
    positions. Never include argument values or keys supplied by the caller.
    """

    def __init__(self, code: str, message: str, *, path: tuple[str | int, ...] = ()) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.path = path
