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


def test_the_stored_form_is_lowercase_hex_that_differs_from_its_input():
    """A link presenting a stored hash is looked up by the hash of that hash: no match."""
    token_hash = hash_link_token("emailed-token")

    assert re.fullmatch(r"[0-9a-f]{64}", token_hash)
    assert hash_link_token(token_hash) != token_hash
