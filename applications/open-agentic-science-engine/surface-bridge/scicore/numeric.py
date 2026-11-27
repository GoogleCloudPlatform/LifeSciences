# Copyright 2026 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""A bool is not a number.

Why this module exists (GitHub issue #73)
-----------------------------------------
``bool`` is a subclass of ``int`` in Python, so ``isinstance(True, int)`` and
``isinstance(False, (int, float))`` are both true. A validator or aggregator
written that way accepts a flag as a measurement: ``True`` passes as 1, a
``False`` that meant "not measured" passes as 0, and an Elo, a volume or a
relevance score of ``True`` is formatted as ``1.00``.

These two predicates say what those sites meant. They change nothing else about
the value: NaN and infinities are still floats here, and deciding whether a
non-finite number is acceptable is the caller's business.

``scripts/check_bool_not_number.py`` flags any ``isinstance(x, int)`` /
``isinstance(x, (int, float))`` / ``numbers.Real`` check that does not exclude
``bool``, in both repositories.
"""

from __future__ import annotations

from typing import Any

__all__ = ["is_integer", "is_real_number"]


def is_real_number(value: Any) -> bool:
    """True for an ``int`` or ``float`` (including subclasses) that is not a ``bool``."""
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def is_integer(value: Any) -> bool:
    """True for an ``int`` (including subclasses) that is not a ``bool``."""
    return isinstance(value, int) and not isinstance(value, bool)
