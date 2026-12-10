"""Matrix suppression of the gateway's non-conversational status family (t_01d82e41).

Background-review summaries ("💾 Self-improvement review: ..."), post-update results
("✅ Hermes update finished ..."), and gateway-restart bumps ("♻️ Gateway restarted ...")
are lifecycle status, not conversation. They reach the Matrix adapter through the gateway's
status lane (``_send_status_text`` -> ``adapter.send``), bypassing every ``display.*`` knob,
so shared rooms received machine chatter no config could turn off.

Contract pinned here:

* A send tagged ``metadata["non_conversational"]`` (or matching the status-family bridge
  regexes for pre-tagging traffic) is DROPPED by default.
* ``platforms.matrix.extra.deliver_non_conversational: true``
  (or ``MATRIX_DELIVER_NON_CONVERSATIONAL``) opts the profile back in.
* A turn-final send (``metadata["notify"]``) is never dropped, even when its text happens
  to look like the family — the user's answer always outranks the heuristic.
* Lanes that already have their own knobs (the "⏳ Working — N min" long-running heartbeat
  and "[Background process ...]" completions) are NOT part of the Matrix drop family;
  dropping them here would silently override ``tool_progress`` /
  ``background_process_notifications``. Discord's *history* list is broader because history
  filtering has no delivery cost; a send-time drop does.
"""

import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest

from gateway.config import Platform, PlatformConfig

REVIEW_LINE = "💾 Self-improvement review: Memory updated"
LEGACY_REVIEW_LINE = "💾 Skill 'hermes-gateway-display-config' patched"
UPDATE_LINE = "✅ Hermes update finished (exit 0)"
UPDATE_FAILED_LINE = "❌ Hermes update failed (exit 1)"
RESTART_LINE = "♻️ Gateway restarted successfully"
WORKING_LINE = "⏳ Working — 3 min"
BACKGROUND_LINE = "[Background process proc_1 finished with exit code 0]"
NORMAL_LINE = "Deploy is live on llmbox; the gate went green at 22:31."

ROOM = "!room1:example.org"


def _make_adapter(**extra):
    """MatrixAdapter with a mocked client; ``_send_room_message`` is the wire spy.

    Mirrors ``tests/gateway/test_matrix_handoff_thread.py``: no live mautrix needed.
    """
    from plugins.platforms.matrix.adapter import MatrixAdapter

    config = PlatformConfig(
        enabled=True,
        token="syt_test_token",
        extra={
            "homeserver": "https://matrix.example.org",
            "user_id": "@hermes:example.org",
            **extra,
        },
    )
    adapter = MatrixAdapter(config)
    adapter._client = MagicMock()  # truthy: a client is connected
    adapter._send_room_message = AsyncMock(return_value="$evt1")
    return adapter


def _wire_calls(adapter):
    return adapter._send_room_message.await_args_list


def _send(adapter, content, metadata=None):
    return asyncio.run(adapter.send(ROOM, content, metadata=metadata))


class TestDefaultDrop:
    """Without the opt-in, the status family never reaches the room."""

    def test_review_summary_dropped(self):
        adapter = _make_adapter()
        result = _send(adapter, REVIEW_LINE, metadata={"_interim_send": True, "non_conversational": True})
        assert result.success is True
        assert result.message_id is None
        assert not _wire_calls(adapter)

    def test_tagged_arbitrary_status_text_dropped(self):
        """The metadata flag is the carrier; the text shape does not need to match a regex."""
        adapter = _make_adapter()
        _send(adapter, "Rebuilding the prompt-cache index…", metadata={"non_conversational": True})
        assert not _wire_calls(adapter)

    @pytest.mark.parametrize("content", [REVIEW_LINE, LEGACY_REVIEW_LINE, UPDATE_LINE,
                                         UPDATE_FAILED_LINE, RESTART_LINE])
    def test_untagged_bridge_covers_the_family(self, content):
        """Pre-tagging (legacy) traffic with no metadata flag is recognized by shape."""
        adapter = _make_adapter()
        result = _send(adapter, content, metadata=None)
        assert result.success is True
        assert not _wire_calls(adapter)

    def test_thread_metadata_without_flag_still_drops_by_shape(self):
        adapter = _make_adapter()
        _send(adapter, REVIEW_LINE, metadata={"thread_id": "$root"})
        assert not _wire_calls(adapter)


class TestOptIn:
    """``deliver_non_conversational`` restores delivery."""

    @pytest.mark.parametrize("value", [True, "true", "yes", "1"])
    def test_opt_in_values_deliver(self, value):
        adapter = _make_adapter(deliver_non_conversational=value)
        result = _send(adapter, REVIEW_LINE, metadata={"_interim_send": True, "non_conversational": True})
        assert result.success is True
        assert result.message_id == "$evt1"
        assert len(_wire_calls(adapter)) == 1

    def test_opt_in_false_keeps_the_drop(self):
        adapter = _make_adapter(deliver_non_conversational="false")
        _send(adapter, REVIEW_LINE)
        assert not _wire_calls(adapter)


class TestFamilyScoping:
    """What must NOT be dropped: answers, normal chatter, and knob-governed lanes."""

    def test_normal_message_delivered(self):
        adapter = _make_adapter()
        result = _send(adapter, NORMAL_LINE)
        assert result.success is True
        assert len(_wire_calls(adapter)) == 1

    def test_turn_final_reply_never_dropped(self):
        """A final answer whose text mimics the family still reaches the user."""
        adapter = _make_adapter()
        _send(adapter, REVIEW_LINE, metadata={"notify": True})
        assert len(_wire_calls(adapter)) == 1

    @pytest.mark.parametrize("content", [WORKING_LINE, BACKGROUND_LINE])
    def test_knob_governed_lanes_are_not_in_the_matrix_family(self, content):
        """⏳ heartbeats and background-process bumps have their own display knobs; the
        Matrix gate must not silently override them."""
        adapter = _make_adapter()
        _send(adapter, content, metadata={"_interim_send": True})
        assert len(_wire_calls(adapter)) == 1


class TestGatewayMetadataTagging:
    """``_non_conversational_metadata`` tags Matrix in addition to Discord."""

    @pytest.mark.parametrize("platform", ["discord", "matrix", Platform.MATRIX])
    def test_tagged_platforms(self, platform):
        from gateway.run import _non_conversational_metadata
        meta = _non_conversational_metadata({"thread_id": "$t"}, platform=platform)
        assert meta["non_conversational"] is True
        assert meta["thread_id"] == "$t"

    @pytest.mark.parametrize("platform", ["telegram", Platform.TELEGRAM, None])
    def test_untagged_platforms_untouched(self, platform):
        from gateway.run import _non_conversational_metadata
        assert _non_conversational_metadata({"a": 1}, platform=platform) == {"a": 1}
        assert _non_conversational_metadata(None, platform=platform) is None
