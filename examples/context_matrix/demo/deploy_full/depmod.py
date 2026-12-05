"""Dependency available only in the ``full`` deployment context."""

VALUE = "depmod-from-the-full-deployment"


def describe() -> str:
    """Describe which deployment provides this module."""
    return "full deployment dependency"
