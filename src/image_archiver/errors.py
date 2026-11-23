class ImageArchiverError(Exception):
    """Expected operational failure suitable for a concise CLI message."""


class ToolchainError(ImageArchiverError):
    """A required backend is missing, incompatible, or failed validation."""


class IntegrityError(ImageArchiverError):
    """An integrity or round-trip comparison failed."""


class UnsafePathError(ImageArchiverError):
    """A path would make an operation unsafe or ambiguous."""


class StageError(ImageArchiverError):
    """An external pipeline stage failed."""


class ResourceLimitError(StageError):
    """A monitored space/expansion guard stopped an incomplete block."""
