"""strict_mentions (t_f63f2201): opt-in ``@name`` addressing without reviving bare words.

Fleet contract (hotfix 946b982013, Evan 2026-12-09): bare-word localpart AND bare
``@name`` tokens wake nobody; only full MXID, MSC3952 ``m.mentions.user_ids``, and a
matrix.to pill address a bot (``@room`` via ``room_mention_wake`` aside). This flag,
default off, additionally accepts an explicit ``@localpart(:domain)?`` sigil token —
Evan's room rule counts that as addressed. The shared corpus pins both columns, so the
default path staying byte-identical to the fleet contract is explicit, not incidental.
"""

import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from gateway.config import PlatformConfig

_PILL_HTML = '<a href="https://matrix.to/#/@hermes:example.org">Hermes</a> help'

# (body, formatted_body, m.mentions.user_ids, strict_wakes, default_wakes)
# default = fleet contract post hotfix 946b982013 (full MXID / m.mentions / pill only).
_MENTION_CORPUS = [
    pytest.param("the ops team reviewed hermes today", None, None, False, False, id="bare-word"),
    pytest.param("Hermes can you help?", None, None, False, False, id="bare-word-capitalized"),
    pytest.param("@hermes help", None, None, True, False, id="sigil-bare"),
    pytest.param("@HERMES help", None, None, True, False, id="sigil-case-insensitive"),
    pytest.param("@hermes:example.org help", None, None, True, True, id="sigil-full-mxid"),
    pytest.param("ping @hermes:other.example please", None, None, True, False, id="sigil-other-domain"),
    pytest.param("Hermes help", _PILL_HTML, None, True, True, id="pill"),
    pytest.param("please reply", None, ["@hermes:example.org"], True, True, id="m-mentions"),
    pytest.param("hey @alice:example.org check this", None, ["@alice:example.org"], False, False,
                 id="m-mentions-other-user"),
    pytest.param("ping @hermes-agent now", None, None, False, False, id="longer-localpart-hyphen-not-us"),
    pytest.param("ping @hermes2 now", None, None, False, False, id="longer-localpart-alnum-not-us"),
    pytest.param("ops@hermes:example.org forwarded this", None, None, True, True, id="sigil-after-punct"),
    # Embedded sigils (review r1, 2026-12-10): host/e-mail/URL addressing is prose, not an
    # address to the bot. The full-MXID substring leg (main's hotfix behavior) stays as-is.
    pytest.param("see x@hermes docs", None, None, False, False, id="embedded-sigil-mid-word"),
    pytest.param("ssh user@hermes help", None, None, False, False, id="embedded-sigil-ssh-host"),
    pytest.param("rsync user@hermes:/srv/x now", None, None, False, False, id="embedded-sigil-rsync-path"),
    pytest.param("see https://ex.com/@hermes/page", None, None, False, False, id="embedded-sigil-url-path"),
    # Sigil lives only in the HTML (card: body/formatted_body). Spec clients mirror the
    # mention into body too; this leg covers HTML-only senders. Default mode unchanged.
    pytest.param("please look", "<em>@hermes</em> take a look", None, True, False,
                 id="sigil-in-formatted-body"),
    pytest.param("contact us", '<a href="mailto:ops@hermes.com">email the ops alias</a>', None, False, False,
                 id="mailto-only-in-formatted-body"),
    # URL separators before the @ (review r2, 2026-12-10): query/fragment/percent runs in a
    # pasted link are prose. '+' is the ONE priced-open prefix (hello+@hermes = encoded space).
    pytest.param("go https://ex.com/x?a=@hermes now", None, None, False, False, id="url-param-eq-sigil"),
    pytest.param("link https://ex.com/x?b=1&user=@hermes ok", None, None, False, False, id="url-param-amp-sigil"),
    pytest.param("url https://ex.com/?q=@hermes", None, None, False, False, id="url-param-tail-sigil"),
    pytest.param("url https://ex.com/x#frag=@hermes", None, None, False, False, id="url-fragment-sigil"),
    pytest.param("enc https://ex.com/?t=%@hermes", None, None, False, False, id="url-percent-sigil"),
]


def _make_adapter(strict=None):
    """MatrixAdapter with mocked config; ``strict`` None leaves the flag at its default."""
    from plugins.platforms.matrix.adapter import MatrixAdapter

    extra = {
        "homeserver": "https://matrix.example.org",
        "user_id": "@hermes:example.org",
    }
    if strict is not None:
        extra["strict_mentions"] = strict
    adapter = MatrixAdapter(PlatformConfig(enabled=True, token="syt_test_token", extra=extra))
    adapter._text_batch_delay_seconds = 0
    adapter.handle_message = AsyncMock()
    adapter._startup_ts = time.time() - 10  # avoid startup grace filter
    return adapter


def _make_event(body, formatted_body=None, mention_user_ids=None, room_mentioned=None,
                sender="@alice:example.org", event_id="$evt1", room_id="!room1:example.org"):
    content = {"body": body, "msgtype": "m.text"}
    if formatted_body:
        content["formatted_body"] = formatted_body
        content["format"] = "org.matrix.custom.html"
    if mention_user_ids is not None or room_mentioned is not None:
        content["m.mentions"] = {}
        if mention_user_ids is not None:
            content["m.mentions"]["user_ids"] = mention_user_ids
        if room_mentioned is not None:
            content["m.mentions"]["room"] = room_mentioned
    return SimpleNamespace(
        sender=sender, event_id=event_id, room_id=room_id,
        timestamp=int(time.time() * 1000), content=content)


# ---------------------------------------------------------------------------
# _is_bot_mentioned corpus: strict column vs legacy column
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("body,html,user_ids,strict_wakes,default_wakes", _MENTION_CORPUS)
def test_strict_on_corpus(body, html, user_ids, strict_wakes, default_wakes):
    adapter = _make_adapter(strict=True)
    assert adapter._strict_mentions is True
    assert adapter._is_bot_mentioned(body, html, user_ids) is strict_wakes


@pytest.mark.parametrize("body,html,user_ids,strict_wakes,default_wakes", _MENTION_CORPUS)
def test_default_mode_is_fleet_contract(body, html, user_ids, strict_wakes, default_wakes):
    """Flag off (explicit and defaulted): verdicts pinned to the fleet-contract matcher."""
    for adapter in (_make_adapter(strict=False), _make_adapter()):
        assert adapter._strict_mentions is False
        assert adapter._is_bot_mentioned(body, html, user_ids) is default_wakes


# ---------------------------------------------------------------------------
# Config plumbing: env var and YAML extra both arm the flag; default is off
# ---------------------------------------------------------------------------


def test_default_off_without_any_config(monkeypatch):
    monkeypatch.delenv("MATRIX_STRICT_MENTIONS", raising=False)
    assert _make_adapter()._strict_mentions is False


def test_env_var_arms_strict(monkeypatch):
    monkeypatch.setenv("MATRIX_STRICT_MENTIONS", "true")
    assert _make_adapter()._strict_mentions is True


def test_yaml_extra_arms_strict():
    assert _make_adapter(strict=True)._strict_mentions is True


def test_yaml_bridge_seeds_strict_mentions(monkeypatch):
    """config.yaml ``strict_mentions: true`` reaches extra AND the MATRIX_ env var."""
    from plugins.platforms.matrix import adapter as matrix_adapter

    monkeypatch.delenv("MATRIX_STRICT_MENTIONS", raising=False)
    seeded = matrix_adapter._apply_yaml_config({}, {"strict_mentions": True})
    assert seeded == {"strict_mentions": True}
    assert matrix_adapter.os.environ["MATRIX_STRICT_MENTIONS"] == "true"


# ---------------------------------------------------------------------------
# @room semantics must not move (Evan ruling 2026-12-09, on-card)
# ---------------------------------------------------------------------------


def test_room_flag_still_wakes_with_strict_on():
    adapter = _make_adapter(strict=True)
    assert adapter._content_mentions_bot("everyone stand up", {"m.mentions": {"room": True}})


def test_room_flag_still_ignored_when_wake_off_even_with_strict_on():
    adapter = _make_adapter(strict=True)
    adapter._room_mention_wake = False
    assert not adapter._content_mentions_bot("everyone stand up", {"m.mentions": {"room": True}})


# ---------------------------------------------------------------------------
# End-to-end through the require-mention gate in _on_room_message
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_bare_word_does_not_wake_with_strict_on(monkeypatch):
    monkeypatch.delenv("MATRIX_REQUIRE_MENTION", raising=False)
    monkeypatch.delenv("MATRIX_FREE_RESPONSE_ROOMS", raising=False)
    monkeypatch.delenv("MATRIX_ROOM_MENTION_WAKE", raising=False)
    monkeypatch.setenv("MATRIX_AUTO_THREAD", "false")
    monkeypatch.setenv("MATRIX_STRICT_MENTIONS", "true")

    adapter = _make_adapter()
    await adapter._on_room_message(_make_event("the hermes deployment looks healthy"))
    adapter.handle_message.assert_not_awaited()


@pytest.mark.asyncio
async def test_bare_word_still_does_not_wake_with_strict_off(monkeypatch):
    """Regression vs THIS PR: the default path stays exactly the fleet contract."""
    monkeypatch.delenv("MATRIX_REQUIRE_MENTION", raising=False)
    monkeypatch.delenv("MATRIX_FREE_RESPONSE_ROOMS", raising=False)
    monkeypatch.delenv("MATRIX_ROOM_MENTION_WAKE", raising=False)
    monkeypatch.delenv("MATRIX_STRICT_MENTIONS", raising=False)
    monkeypatch.setenv("MATRIX_AUTO_THREAD", "false")

    adapter = _make_adapter()
    await adapter._on_room_message(_make_event("the hermes deployment looks healthy"))
    adapter.handle_message.assert_not_awaited()


@pytest.mark.asyncio
async def test_bare_sigil_does_not_wake_with_strict_off(monkeypatch):
    monkeypatch.delenv("MATRIX_REQUIRE_MENTION", raising=False)
    monkeypatch.delenv("MATRIX_FREE_RESPONSE_ROOMS", raising=False)
    monkeypatch.delenv("MATRIX_ROOM_MENTION_WAKE", raising=False)
    monkeypatch.delenv("MATRIX_STRICT_MENTIONS", raising=False)
    monkeypatch.setenv("MATRIX_AUTO_THREAD", "false")

    adapter = _make_adapter()
    await adapter._on_room_message(_make_event("@hermes help"))
    adapter.handle_message.assert_not_awaited()


@pytest.mark.asyncio
async def test_bare_sigil_wakes_with_strict_on(monkeypatch):
    monkeypatch.delenv("MATRIX_REQUIRE_MENTION", raising=False)
    monkeypatch.delenv("MATRIX_FREE_RESPONSE_ROOMS", raising=False)
    monkeypatch.delenv("MATRIX_ROOM_MENTION_WAKE", raising=False)
    monkeypatch.setenv("MATRIX_AUTO_THREAD", "false")
    monkeypatch.setenv("MATRIX_STRICT_MENTIONS", "true")

    adapter = _make_adapter()
    await adapter._on_room_message(_make_event("@hermes help"))
    adapter.handle_message.assert_awaited_once()
    msg = adapter.handle_message.await_args.args[0]
    assert msg.text == "help"


@pytest.mark.asyncio
async def test_pill_only_wakes_with_strict_on(monkeypatch):
    monkeypatch.delenv("MATRIX_REQUIRE_MENTION", raising=False)
    monkeypatch.delenv("MATRIX_FREE_RESPONSE_ROOMS", raising=False)
    monkeypatch.delenv("MATRIX_ROOM_MENTION_WAKE", raising=False)
    monkeypatch.setenv("MATRIX_AUTO_THREAD", "false")
    monkeypatch.setenv("MATRIX_STRICT_MENTIONS", "true")

    adapter = _make_adapter()
    await adapter._on_room_message(_make_event("Hermes help", formatted_body=_PILL_HTML))
    adapter.handle_message.assert_awaited_once()
