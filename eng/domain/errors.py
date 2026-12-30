"""Errors that can be shown directly to a caller."""


class No(Exception):
    """Refused. Nothing was changed."""


class ValidationError(No, ValueError):
    """An invalid input value."""
