"""The standalone Matrix sender (cron / send_message without a live adapter) must emit the same
sanitized ``formatted_body`` as the adapter: raw HTML and non-allowlisted link schemes in the
Markdown never reach the Matrix client as live markup (#42667)."""

import pytest

pytest.importorskip("markdown")


@pytest.mark.parametrize("message", [
    'hi <img src=x onerror="alert(1)"> **bold**',
    "[click](javascript:alert(1))",
    "[click](&#x6a;avascript:alert(1))",
    "<script>alert(1)</script> after",
    '<a href="data:text/html,x">x</a>',
])
def test_standalone_payload_formatted_body_is_sanitized(message):
    from html.parser import HTMLParser

    from plugins.platforms.matrix.adapter import _standalone_payloads

    html = "".join(p.get("formatted_body", "") for p in _standalone_payloads(message)).lower()
    for needle in ("<img", "onerror", "<script", "javascript:", "data:"):
        assert needle not in html, (needle, html)
    hrefs = []

    class _Hrefs(HTMLParser):  # attribute values arrive entity-decoded, as a client sees them
        def handle_starttag(self, tag, attrs):
            hrefs.extend(v or "" for k, v in attrs if k == "href")

    _Hrefs().feed(html)
    assert not [h for h in hrefs if h.strip().startswith(("javascript:", "data:"))], (hrefs, html)


def test_standalone_payload_keeps_safe_formatting():
    from plugins.platforms.matrix.adapter import _standalone_payloads

    (payload,) = _standalone_payloads("# Title\n\n**bold** [site](https://example.com) $x^2$")
    html = payload["formatted_body"]
    assert "<strong>Title</strong>" in html
    assert "<strong>bold</strong>" in html
    assert '<a href="https://example.com">site</a>' in html
    assert 'data-mx-maths="x^2"' in html


def _adapter_html(message):
    from gateway.config import PlatformConfig
    from plugins.platforms.matrix.adapter import MatrixAdapter

    adapter = MatrixAdapter(PlatformConfig(
        enabled=True, token="syt_test_token",
        extra={"homeserver": "https://matrix.example.org", "user_id": "@bot:example.org"}))
    # An absent formatted_body is the adapter's safe plain-text fallback: the sanitizer
    # emitted no HTML it would not contradict ``body`` with (markdown 3.10 downgrades these
    # tex-in-href anchors to plain text entirely; the locked 3.11 keeps a sanitized anchor).
    # Nothing is sent as HTML then, so the breakout assertions below hold vacuously — the
    # same ``.get`` the standalone helper uses.
    return adapter._build_text_message_content(message).get("formatted_body", "")


def _standalone_html(message):
    from plugins.platforms.matrix.adapter import _standalone_payloads

    return "".join(p.get("formatted_body", "") for p in _standalone_payloads(message))


@pytest.mark.parametrize("render", [_adapter_html, _standalone_html], ids=["adapter", "standalone"])
@pytest.mark.parametrize("message", [
    "[x](https://e.com/$onmouseover=alert(1)//$)",
    "[x](https://e.com/$ onfocus=alert(1) autofocus tabindex=1 //$)",
    '<a href="https://e.com/$x onclick=alert(1)$">x</a>',
])
def test_tex_in_link_url_cannot_break_out_of_href(render, message):
    from html.parser import HTMLParser

    html = render(message)
    seen = []

    class _Attrs(HTMLParser):
        def handle_starttag(self, tag, attrs):
            seen.append((tag, [k for k, _ in attrs]))

    _Attrs().feed(html)
    for tag, keys in seen:
        assert not [k for k in keys if k.startswith("on") or k in {"autofocus", "tabindex"}], (tag, keys, html)
        if tag == "a":
            assert keys in ([], ["href"]), (keys, html)
    assert "data-mx-maths" not in html, html


@pytest.mark.parametrize("render", [_adapter_html, _standalone_html], ids=["adapter", "standalone"])
def test_tex_in_link_text_still_renders(render):
    html = render("see [the $x^2$ term](https://example.com) and $$y$$")
    assert '<span data-mx-maths="x^2">x^2</span>' in html
    assert '<div data-mx-maths="y">y</div>' in html
    assert 'href="https://example.com"' in html


def test_long_cjk_standalone_chunks_keep_formatted_payloads():
    from plugins.platforms.matrix.adapter import (
        _MAX_CONTENT_BYTES, _standalone_event_bytes, _standalone_payloads,
    )

    payloads = _standalone_payloads("# " + "界" * 4200)

    assert payloads
    assert any("formatted_body" in payload for payload in payloads)
    assert all(_standalone_event_bytes(payload) <= _MAX_CONTENT_BYTES for payload in payloads)


def test_long_cjk_standalone_chunks_have_consistent_part_numbers():
    import re

    from plugins.platforms.matrix.adapter import (
        _MAX_CONTENT_BYTES, _standalone_event_bytes, _standalone_payloads,
    )

    payloads = _standalone_payloads("# " + "界" * 4200)

    assert len(payloads) > 1
    markers = [re.findall(r"\((\d+)/(\d+)\)", payload["body"]) for payload in payloads]
    assert all(len(parts) == 1 for parts in markers)
    assert [int(parts[0][0]) for parts in markers] == list(range(1, len(payloads) + 1))
    assert all(int(parts[0][1]) == len(payloads) for parts in markers)
    assert all(_standalone_event_bytes(payload) <= _MAX_CONTENT_BYTES for payload in payloads)


def test_long_plain_standalone_chunks_have_consistent_part_numbers_and_caps():
    import re

    from plugins.platforms.matrix.adapter import (
        MATRIX_MAX_MESSAGE_LENGTH_CEILING, _MAX_CONTENT_BYTES, _standalone_event_bytes,
        _standalone_payloads, _utf8_len,
    )

    payloads = _standalone_payloads("word " * 4000)

    assert len(payloads) > 1
    markers = [re.findall(r"\((\d+)/(\d+)\)", payload["body"]) for payload in payloads]
    assert all(len(parts) == 1 for parts in markers), markers
    assert [int(parts[0][0]) for parts in markers] == list(range(1, len(payloads) + 1))
    assert all(int(parts[0][1]) == len(payloads) for parts in markers)
    assert all(
        _utf8_len(payload["body"]) <= MATRIX_MAX_MESSAGE_LENGTH_CEILING
        for payload in payloads
    )
    assert all(_standalone_event_bytes(payload) <= _MAX_CONTENT_BYTES for payload in payloads)


def test_standalone_split_preserves_literal_part_like_suffix():
    from plugins.platforms.matrix.adapter import _standalone_payloads

    payloads = _standalone_payloads("word " * 4000 + " (1/2)")

    assert len(payloads) > 1
    total = len(payloads)
    assert payloads[-1]["body"].endswith(f" (1/2) ({total}/{total})"), payloads[-1]["body"][-80:]


def test_standalone_event_split_preserves_literal_part_like_suffix():
    from plugins.platforms.matrix.adapter import _standalone_payloads

    payloads = _standalone_payloads("界" * 4200 + " (1/2)")

    assert len(payloads) > 1
    total = len(payloads)
    assert payloads[-1]["body"].endswith(f" (1/2) ({total}/{total})"), payloads[-1]["body"][-80:]
