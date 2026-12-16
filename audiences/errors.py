"""Errors of the audiences module."""


class CannotAddError(Exception):
    """Someone can't be added to a room, and trying again won't help."""
