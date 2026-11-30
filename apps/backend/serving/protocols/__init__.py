"""The formats of the inference protocols: Chat Completions, Messages and Responses.

What the gateway does to their request and response bodies: the element limits
checked before validation (:mod:`.request_limits`), the translation between the
Responses API and Chat Completions (:mod:`.responses_translator`), the chat
serializer modes (:mod:`.openai_chat_serializer`) and the structured-output
checks (:mod:`.structured_output`). None of them opens a connection or touches
storage; a structured-output retry is passed in by its caller. Routing,
billing and logging stay with the surfaces that call them.

See docs/agents/plans/2026-11-29-serving-module-layout.md.
"""
