"""Keep secondary views off the Analyzer's first-frame import path."""

from importlib import import_module
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .analyzer import AnalyzerView
    from .messages import MessagesView
    from .peers import PeersView
    from .settings import SettingsView

__all__ = [
    "AnalyzerView",
    "PeersView",
    "MessagesView",
    "SettingsView",
]


def __getattr__(name: str) -> type:
    if name not in __all__:
        raise AttributeError(name)
    module = import_module(f".{name.removesuffix('View').lower()}", __name__)
    view = globals()[name] = getattr(module, name)
    return view
