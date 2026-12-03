"""Shared, dependency-light contracts between runtime layers.

The package surface is split into four generated aggregate modules; this
module is the single stable import surface for every runtime layer.
"""

from __future__ import annotations

from ._aggregate1 import *
from ._aggregate2 import *
from ._aggregate3 import *
from ._aggregate4 import *

from . import _aggregate1 as _a1
from . import _aggregate2 as _a2
from . import _aggregate3 as _a3
from . import _aggregate4 as _a4

__all__ = [
    *_a1.__all__,
    *_a2.__all__,
    *_a3.__all__,
    *_a4.__all__,
]
