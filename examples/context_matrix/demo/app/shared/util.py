"""Small shared utility used by the demo application."""

GREETING = "hello"


def greeting(name: str) -> str:
    """Return a greeting for ``name``."""
    return f"{GREETING}, {name}!"
