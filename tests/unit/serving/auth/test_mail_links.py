"""The tokens of reset and verification links, and the hash a link is stored by."""

from __future__ import annotations

import hashlib
import re

from serving.auth.mail_links import hash_link_token, new_link_token


def test_a_new_link_token_comes_with_the_hash_to_store():
    token, token_hash = new_link_token()

    assert re.fullmatch(r"[A-Za-z0-9_-]{43}", token)
    assert token_hash == hash_link_token(token) == hashlib.sha256(token.encode()).hexdigest()
    assert token_hash != token


def test_every_link_token_is_new():
    tokens = {new_link_token()[0] for _ in range(100)}

    assert len(tokens) == 100
