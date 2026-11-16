from __future__ import annotations

from typing import TYPE_CHECKING


if TYPE_CHECKING:
    try:
        from devpi_server.model.base import BaseIndex
    except ImportError:
        from devpi_server.model import BaseStage as BaseIndex  # noqa: F401


try:
    from devpi_server.config import DevpiArgumentParser
except ImportError:
    from devpi_server.config import MyArgumentParser as DevpiArgumentParser

try:
    from devpi_server import thread as devpithread
except ImportError:
    from devpi_server import mythread as devpithread


try:
    from devpi_server.thread import DevpiThread
except ImportError:
    from devpi_server.mythread import MyThread as DevpiThread


try:
    import tomllib
except ImportError:
    import tomli as tomllib


__all__ = [
    "DevpiArgumentParser",
    "DevpiThread",
    "devpithread",
    "tomllib",
]
