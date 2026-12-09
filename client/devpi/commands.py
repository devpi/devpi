from __future__ import annotations

from typing import TYPE_CHECKING


if TYPE_CHECKING:
    from .main import Hub
    from argparse import Namespace
    from typing import Callable
    from typing import Optional

    SubCommand = Callable[[Hub, Optional[Namespace]], Optional[int]]
