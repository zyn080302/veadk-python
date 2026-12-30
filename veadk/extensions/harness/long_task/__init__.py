"""Optional VeADK bindings; the independent core is loaded only when enabled."""

from .config import LongTaskConfig

__all__ = ["LongTaskConfig", "LongTaskPlugin"]


def __getattr__(name):
    if name == "LongTaskPlugin":
        from .plugin import LongTaskPlugin

        return LongTaskPlugin
    raise AttributeError(name)
