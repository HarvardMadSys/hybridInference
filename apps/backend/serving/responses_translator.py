"""Moved to :mod:`serving.protocols.responses_translator`; this old path is an alias of it.

See docs/agents/plans/2026-11-29-serving-module-layout.md.
"""

import sys

from serving.protocols import responses_translator

sys.modules[__name__] = responses_translator
