"""Moved to :mod:`serving.protocols.openai_chat_serializer`; this old path is an alias of it.

See docs/agents/plans/2026-11-29-serving-module-layout.md.
"""

import sys

from serving.protocols import openai_chat_serializer

sys.modules[__name__] = openai_chat_serializer
