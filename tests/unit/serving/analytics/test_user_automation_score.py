"""Log-time features are independent of the site's classification model."""

from serving.storage.utils import user_message_stats


async def test_user_message_stats_non_chat_is_none() -> None:
    assert await user_message_stats(None) == (None, None, None)
    assert await user_message_stats("raw completion string") == (None, None, None)
    assert await user_message_stats([]) == (None, None, None)
    assert await user_message_stats([{"role": "system", "content": "x"}]) == (None, None, None)


async def test_user_message_stats_uses_latest_user_message() -> None:
    prompt = [
        {"role": "system", "content": "You are a bot"},
        {"role": "user", "content": "first question"},
        {"role": "assistant", "content": "an answer"},
        {"role": "user", "content": "the newest user turn"},
    ]
    chars, entropy, h = await user_message_stats(prompt)
    assert chars == len("the newest user turn")
    assert entropy > 0
    assert isinstance(h, int)
    # Signed 64-bit range (Postgres BIGINT).
    assert -(2**63) <= h < 2**63
