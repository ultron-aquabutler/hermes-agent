"""Regression tests for Telegram HTML-vs-Markdown send-format detection.

Background
----------
On 2026-10-29 a message posted to Bryan's Telegram DM arrived with literal
``<b>`` tags visible in the text. The gateway reply path hard-coded
``ParseMode.MARKDOWN_V2`` with no HTML detection. Telegram's MarkdownV2
reserved set contains ``>`` but NOT ``<``, so the MarkdownV2 escaper escaped
the ``>`` of ``</b>`` and left the ``<`` alone::

    input:    <b>Bold</b>
    escaped:  <b\\>Bold</b\\>

Telegram accepts that with HTTP 200 — it is NOT a parse error — and renders the
tags literally. Nothing failed, so nothing was logged.

These tests assert on the *parse mode chosen* and on the *absence of
``<b\\>``-style escapes*, not on a rendered screenshot.

The detection routine is shared with the ``_send_telegram`` tool
(``tools/send_message_senders.py::_telegram_format``) so the two paths cannot
diverge again.
"""

import pytest

from plugins.platforms.telegram.adapter import TelegramAdapter
from plugins.platforms.telegram.telegram_markdown import (
    escape_html_text,
    has_html_tags,
    strip_html_tags,
)

try:
    from telegram.constants import ParseMode
except Exception:  # pragma: no cover - telegram package may be mocked out
    ParseMode = None


@pytest.fixture()
def adapter():
    """An adapter with no live bot — ``format_for_send`` is pure."""
    return TelegramAdapter.__new__(TelegramAdapter)


# =========================================================================
# The original bug: '<b>' in a reply rendered as literal raw tags
# =========================================================================


class TestGatewayReplyHtmlDetection:
    @pytest.mark.asyncio
    async def test_final_stream_edit_uses_shared_html_mode(self, adapter, monkeypatch):
        """The streamed-reply final edit must share the send path's HTML decision."""
        adapter._bot = object()
        adapter.MAX_MESSAGE_LENGTH = 4096
        adapter._last_overflow_preview = {}
        monkeypatch.setattr(adapter, "_chat_outbound_slot_remaining", lambda _chat_id: 0)
        monkeypatch.setattr(adapter, "_hold_chat_outbound_slot", lambda _chat_id: None)
        monkeypatch.setattr(adapter, "_rich_eligible", lambda _content: False)
        captured = {}

        async def capture_edit(chat_id, message_id, formatted, plain, warn_fmt, parse_mode):
            captured.update(formatted=formatted, plain=plain, parse_mode=parse_mode)
            return False

        monkeypatch.setattr(adapter, "_edit_markdown_or_plain", capture_edit)
        result = await adapter.edit_message("123", "456", "<b>Bold</b>", finalize=True)

        assert result.success
        assert captured["parse_mode"] == ParseMode.HTML
        assert captured["formatted"] == "<b>Bold</b>"
        assert "<b\\>" not in captured["formatted"]
        assert captured["plain"] == "Bold"

    @pytest.mark.asyncio
    async def test_html_overflow_continuation_uses_html_mode(self, adapter, monkeypatch):
        """Split streamed replies must keep HTML tags in HTML mode on each continuation."""
        from types import SimpleNamespace
        from plugins.platforms.telegram import adapter as telegram_adapter_module

        sent = {}

        class SendBot:
            async def send_message(self, **kwargs):
                sent.update(kwargs)
                return SimpleNamespace(message_id=789)

        async def passthrough(awaitable, **_kwargs):
            return await awaitable

        adapter._bot = SendBot()
        adapter._link_preview_kwargs = dict
        adapter._notification_kwargs = lambda _metadata: {}
        adapter._note_outbound_send = lambda *_args, **_kwargs: None
        monkeypatch.setattr(telegram_adapter_module, "_await_with_thread_deadline", passthrough)

        result = await adapter._send_overflow_continuation(
            "123", "<b>Bold</b>", None, {}, None, None, finalize=True)

        assert result.message_id == 789
        assert sent["parse_mode"] == "HTML"
        assert sent["text"] == "<b>Bold</b>"

    @pytest.mark.asyncio
    async def test_html_draft_uses_html_mode_and_plain_fallback(self, monkeypatch):
        """The private-chat draft stream must not turn HTML into escaped MarkdownV2."""
        from plugins.platforms.telegram import telegram_flood_window

        sent = {}

        class DraftBot:
            async def send_message_draft(self, **kwargs):
                sent.update(kwargs)
                return True

        adapter = TelegramAdapter.__new__(TelegramAdapter)
        adapter._bot = DraftBot()
        adapter.MAX_MESSAGE_LENGTH = 4096
        adapter._rich_messages_enabled = False
        adapter._rich_drafts_enabled = False
        adapter._should_attempt_rich_draft = lambda *_args, **_kwargs: False
        adapter._thread_kwargs_for_draft = lambda *_args, **_kwargs: {}
        adapter._note_outbound_send = lambda *_args, **_kwargs: None
        monkeypatch.setattr(telegram_flood_window, "skipped_draft", lambda *_args, **_kwargs: None)

        result = await telegram_flood_window.send_draft(adapter, "123", 7, "<b>Bold</b>", None)

        assert result.success
        assert sent["parse_mode"] == "HTML"
        assert sent["text"] == "<b>Bold</b>"

    def test_bold_tag_uses_html_parse_mode(self, adapter):
        """A reply containing '<b>' must be sent as HTML, not MarkdownV2."""
        text, mode = adapter.format_for_send("<b>Bold</b>")
        assert mode == ParseMode.HTML
        assert text == "<b>Bold</b>"

    def test_no_markdownv2_escapes_in_html_mode(self, adapter):
        """The regression itself: the buggy output was '<b\\\\>Bold</b\\\\>'.

        That escaped '>' rendered as a visible '>' next to a literal '<',
        producing '<b>Bold</b>' as plain text in the chat.
        """
        text, mode = adapter.format_for_send("<b>Bold</b>")
        assert mode == ParseMode.HTML
        assert "<b\\>" not in text
        assert "</b\\>" not in text
        assert "\\>" not in text
        # The tags themselves are intact, so Telegram renders real bold.
        assert "<b>" in text and "</b>" in text

    @pytest.mark.parametrize("snippet,tag", [
        ("<b>bold</b>", "b"),
        ("<i>italic</i>", "i"),
        ("<code>x</code>", "code"),
        ("<pre>block</pre>", "pre"),
    ])
    def test_each_supported_tag_uses_html_mode(self, adapter, snippet, tag):
        text, mode = adapter.format_for_send(snippet)
        assert mode == ParseMode.HTML
        assert f"<{tag}>" in text
        assert f"</{tag}>" in text

    def test_plain_markdown_still_uses_markdownv2(self, adapter):
        """Markdown replies keep the MarkdownV2 path — no behaviour change."""
        text, mode = adapter.format_for_send("**Bold** and `code`")
        assert mode == ParseMode.MARKDOWN_V2
        assert "<b>" not in text

    def test_empty_content(self, adapter):
        text, mode = adapter.format_for_send("")
        assert text == ""
        assert mode == ParseMode.MARKDOWN_V2


# =========================================================================
# Mixed content: a literal '<' that is NOT a tag must survive intact
# =========================================================================


class TestMixedContentSafety:
    @pytest.mark.parametrize("prose", [
        "a < b",
        "x <y> z",
        "5<10 and 20>15",
        "count < max",
    ])
    def test_prose_less_than_is_not_detected_as_html(self, adapter, prose):
        """A reply with prose '<' must NOT be switched to HTML mode.

        Switching it would break it: Telegram's HTML parser treats '<y>' as an
        unsupported tag and rejects the whole message with HTTP 400.
        """
        _text, mode = adapter.format_for_send(prose)
        assert mode == ParseMode.MARKDOWN_V2, f"{prose!r} was misdetected as HTML"

    def test_real_tag_plus_prose_less_than(self, adapter):
        """Real tags AND prose '<' in the same message: HTML mode, prose escaped.

        The stray '<' must be escaped so Telegram's HTML parser cannot mistake
        it for markup — otherwise the message is dropped or rejected.
        """
        text, mode = adapter.format_for_send("<b>result</b> and a < b")
        assert mode == ParseMode.HTML
        assert "<b>result</b>" in text
        assert "a &lt; b" in text
        assert "a < b" not in text  # the raw '<' must not survive into HTML mode

    def test_real_tag_plus_angle_bracket_pair(self, adapter):
        text, mode = adapter.format_for_send("<b>result</b> and x <y> z")
        assert mode == ParseMode.HTML
        assert "<b>result</b>" in text
        assert "&lt;y&gt;" in text
        assert "<y>" not in text


# =========================================================================
# The shared detection helper
# =========================================================================


class TestHasHtmlTags:
    @pytest.mark.parametrize("text", [
        "<b>bold</b>",
        "<i>italic</i>",
        "<code>x</code>",
        "<pre>block</pre>",
        "<a href='http://example.com'>link</a>",
        "<tg-spoiler>hidden</tg-spoiler>",
        "<blockquote>quoted</blockquote>",
        "<b>a</b> and <i>b</i>",
    ])
    def test_detects_real_tags(self, text):
        assert has_html_tags(text) is True

    @pytest.mark.parametrize("text", [
        "a < b",
        "x <y> z",
        "5<10 and 20>15",
        "<!-- an html comment -->",
        "<notasupportedtag>",
        "a <b and b> c",
        "<b>unclosed",
        "</b>close without open",
        "",
        "no angle brackets at all",
    ])
    def test_rejects_non_html(self, text):
        assert has_html_tags(text) is False

    def test_crossed_nesting_is_rejected(self):
        """Crossed tags are not well-formed — Telegram would reject them."""
        assert has_html_tags("<b>bold <i>both</b></i>") is False


class TestEscapeHtmlText:
    def test_preserves_known_tags(self):
        assert escape_html_text("<b>x</b>") == "<b>x</b>"

    def test_escapes_stray_less_than(self):
        assert escape_html_text("a < b") == "a &lt; b"

    def test_escapes_ampersand(self):
        assert escape_html_text("tom & jerry") == "tom &amp; jerry"

    def test_round_trip_strip(self):
        """strip_html_tags undoes escape_html_text for the plain-text fallback."""
        assert strip_html_tags(escape_html_text("<b>x</b> & y")) == "x & y"


# =========================================================================
# The two send paths must agree (one shared helper, not two copies)
# =========================================================================


class TestSendPathsAgree:
    def test_tool_path_uses_the_same_detection(self):
        """The standalone send path and the reply path must make the SAME
        HTML/Markdown decision for the same input.

        Upstream moved the standalone Telegram sender out of
        ``tools.send_message_senders`` into
        ``plugins.platforms.telegram.standalone``; the shared-decision
        requirement is unchanged, and the seam now lives there.
        """
        from plugins.platforms.telegram.standalone import _telegram_format

        for text in ("<b>bold</b>", "a < b", "x <y> z", "**markdown**"):
            _tool_text, _tool_mode, tool_has_html = _telegram_format(text)
            adapter = TelegramAdapter.__new__(TelegramAdapter)
            _reply_text, reply_mode = adapter.format_for_send(text)
            assert tool_has_html == (reply_mode == ParseMode.HTML), (
                f"paths disagree on {text!r}: tool has_html={tool_has_html}, "
                f"reply mode={reply_mode}")


# =========================================================================
# The MarkdownV2 escaper alone CANNOT fix the defect (AC4 contract)
# =========================================================================


class TestEscaperAloneCannotFixTheDefect:
    """The fix is the send-mode decision, not the MarkdownV2 escaper.

    ``_MDV2_ESCAPE_RE`` deliberately omits ``<``: Telegram's MarkdownV2
    reserved set contains ``>`` but NOT ``<``. Someone "fixing" the literal
    tags by adding ``<`` to that regex would produce ``<\\>Bold<\\/\\>`` --
    still literal tags in the chat.

    These tests pin that reasoning as a *behaviour* contract so the note
    beside the regex cannot rot into a false claim, and so nobody
    re-attempts the regex fix.
    """

    def test_markdownv2_escaping_of_a_tag_does_not_produce_usable_html(self):
        """Escaping ``<`` as well would still NOT yield renderable HTML.

        This is the counterfactual that makes the regex's omission correct:
        the escaper is a MarkdownV2 escaper, so whatever it does to ``<``
        cannot turn a tag into something Telegram renders as HTML.
        """
        import re

        mdv2_with_lt = re.compile(r"([_*\[\]()~`>#<>\\\+\-=|{}.!\\])")
        escaped = mdv2_with_lt.sub(r"\\\1", "<b>Bold</b>")

        # The '>' is escaped either way, so the result is not an HTML tag.
        assert "<b>" not in escaped
        assert "Bold" in escaped
        # ...and it is not valid MarkdownV2 either -- the backslashes land
        # where an HTML parse would need literal angle brackets.
        assert escaped != "<b>Bold</b>"

    def test_only_the_html_send_mode_renders_the_tag(self):
        """The same source text is broken in MarkdownV2 and correct in HTML.

        This is the whole defect in one assertion: the content is not what
        decides whether the user sees tags, the *parse mode* is.
        """
        adapter = TelegramAdapter.__new__(TelegramAdapter)

        html_text, html_mode = adapter.format_for_send("<b>Bold</b>")
        assert html_mode == ParseMode.HTML
        assert html_text == "<b>Bold</b>"

        # Forced down the MarkdownV2 path the tag is mangled and would show
        # literally. (The '<b>' prefix survives because '<' is not a
        # MarkdownV2 reserved character -- which is exactly why the escaper
        # cannot fix this and the send mode must.)
        mdv2_text = adapter.format_message("<b>Bold</b>")
        assert mdv2_text != "<b>Bold</b>"
        assert "\\>" in mdv2_text

    def test_regex_omits_less_than_because_telegram_does_not_reserve_it(self):
        """``<`` is not a MarkdownV2 special character, so it is not escaped.

        Asserted as behaviour of the escaping helper (not by reading the
        regex source), so it stays true even if the pattern is refactored.
        """
        from plugins.platforms.telegram.telegram_markdown import to_markdown_v2

        out = to_markdown_v2("5 < 10 and 20 > 15")
        # '>' IS a MarkdownV2 reserved character and must be escaped;
        # '<' is NOT reserved and must be left alone.
        assert "\\>" in out
        assert "<" in out
        assert "\\<" not in out
