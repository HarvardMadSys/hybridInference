"""Moved to :mod:`serving.protocols.structured_output`; this old path is an alias of it.

See docs/agents/plans/2026-11-29-serving-module-layout.md.
"""

import sys

from serving.protocols import structured_output

sys.modules[__name__] = structured_output
