"""Moved to :mod:`serving.protocols.request_limits`; this old path is an alias of it.

See docs/agents/plans/2026-11-29-serving-module-layout.md.
"""

import sys

from serving.protocols import request_limits

sys.modules[__name__] = request_limits
