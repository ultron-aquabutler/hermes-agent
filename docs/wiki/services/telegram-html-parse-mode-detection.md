# Telegram HTML vs MarkdownV2 Send-Mode Detection (t_313b915e / t_4b28dbb7)

> Wiki page for the gateway Telegram reply-path send-mode detection.
>
> Status: **THE FUNCTIONAL FIX IS LIVE** in `canonical-deploy-live` (commit
> `69d50c611a7`, an ancestor of live HEAD). The running gateway executes the
> fixed code.
>
> The original card `t_4b28dbb7` claimed the fix was absent from
> `canonical-deploy-live`. **That claim was wrong.** PR #8's exact commit
> (`e5df946e985a70989db7786960d11d55dd53b0f0`) and its merge (`9f2fd87d0c9`)
> are indeed NOT in live ancestry — but equivalent, newer functionality landed
> independently via commit `69d50c611a7` ("port the lost stash work onto
> upstream"), using a different file layout (`plugins/platforms/telegram/telegram_markdown.py`
> rather than PR #8's `plugins/platforms/telegram/telegram_format.py`).
>
> **Do not cherry-pick PR #8.** It would re-introduce a parallel helper and a
> second send-mode decision — exactly the drift this fix exists to prevent.
>
> What was still missing was acceptance criterion 4: the `_MDV2_ESCAPE_RE`
> gap was explained ~370 lines away from the regex that omits `<`, so a reader
> editing the regex saw an apparently-missing character with no pointer, and
> the obvious "fix" (adding `<`) would not have worked. That is now documented
> at the regex, with behaviour-contract tests.
>
> Regression: `tests/gateway/test_telegram_html_send_format.py` -> **41 passed**
> (38 pre-existing + 3 added for AC4). RED verified: breaking `has_html_tags()`
> fails 17 tests including the new ones.

## Overview

A Telegram reply containing hand-written HTML — `<b>bold</b>` — arrived in
Bryan's chat with the tags **visible as literal text**. No error was logged and
the send returned HTTP 200, so every error path saw a healthy message.

The gateway reply path hard-coded `ParseMode.MARKDOWN_V2` with no HTML
detection. Telegram's MarkdownV2 reserved set contains `>` but **NOT** `<`, so
the MarkdownV2 escaper escaped the `>` of a tag and left the `<` alone::

    input:    <b>Bold</b>
    escaped:  <b\>Bold</b\>

Telegram accepts that with HTTP 200 — it is **not** a parse error — and renders
it as plain text. Observed 2026-10-29: a 2.5 KB decision summary reached Bryan
with every heading wrapped in visible `<b>` tags.

**The content is not what decides whether the user sees tags — the parse mode
is.** The same source text is broken in MarkdownV2 and correct in HTML.

## Architecture

Three send paths reach Telegram, and they do NOT accept the same input:

| Path | How it is sent | Accepts |
|---|---|---|
| gateway reply (agent answer) | `format_for_send()` -> HTML or MDV2 | either |
| standalone / `_send_telegram` tool | `_telegram_format()` -> HTML or MDV2 | either |
| direct Bot API (`tg_post.sh`) | explicit `parse_mode=HTML` | HTML |

The gateway reply path is:

```
gateway/platforms/base.py::send()
  -> plugins/platforms/telegram/adapter.py::TelegramAdapter.send()
    -> _send_text_locked()
      -> format_for_send(content)      <- ONE decision, on the whole message
        -> escape_html_text(content)   (HTML mode)   or
        -> format_message(content)     (MarkdownV2 mode)
      -> _send_chunks(..., parse_mode)  <- mode threaded through chunking
```

The decision is made **once**, on the whole message, before chunking — so a
reply split across chunks cannot switch modes mid-message.

### The shared decision routine

`plugins/platforms/telegram/telegram_markdown.py` owns the ONE detection
routine every send path uses:

- `has_html_tags(text)` — strict detection. Balanced, well-formed,
  Telegram-supported tags only.
- `escape_html_text(text)` — escapes stray `<`, `>`, `&` while preserving
  valid tags.
- `strip_html_tags(text)` — tag removal.
- `detect_parse_mode(text, *, markdown_formatter=None)` — returns
  `'html'` or `'markdown'`.

`TelegramAdapter.format_for_send()` is the reply-path entry point; it selects
`ParseMode.HTML` when `has_html_tags()` is true, `ParseMode.MARKDOWN_V2`
otherwise.

### Detection is deliberately strict

`has_html_tags()` is **not** a bare `<[a-zA-Z/][^>]*>` sniff. It rejects:

- prose comparisons — `a < b`, `5<10 and 20>15`
- unknown tags — `<notasupportedtag>`
- unbalanced markup — `<b>unclosed`, `</b>close without open`
- crossed nesting — `<b>bold <i>both</b></i>` (Telegram would reject it)
- HTML comments — `<!-- ... -->`
- angle-bracket pairs that are not tags — `x <y> z`
- markup inside code spans or fenced code blocks

This strictness is the whole point. A loose sniff would route ordinary prose
to HTML mode and break it.

## Operation

Nothing to operate. The behaviour is automatic on every gateway reply:

- A reply containing real, well-formed HTML tags -> `ParseMode.HTML`. The
  tags render as formatting and any prose `<` / `>` / `&` around them is
  escaped safely (`<b>result</b> and a < b` -> `<b>result</b> and a &lt; b`).
- Any other reply -> `ParseMode.MARKDOWN_V2`, unchanged from before.

Both were verified against the **running gateway's own environment** (the
`~/.hermes/installs/9fe26f155893f1b4/...` venv, which carries the real
`telegram` SDK — the repo's `.venv` does NOT, which is why a naive
`python -c` probe fails with `ParseMode` unbound):

| Reply | Parse mode | Text sent |
|---|---|---|
| `<b>Mode A LDAP pilot</b> ...` | HTML | tags preserved, no `\>` escapes |
| `<i>i</i> <code>c</code> <pre>p</pre>` | HTML | all supported tags |
| `**bold** markdown reply` | MarkdownV2 | normal path unchanged |
| `a < b is prose` | MarkdownV2 | not misdetected as HTML |
| `<b>result</b> and a < b` | HTML | prose `<` -> `&lt;` |

## Configuration

None. There is no toggle, no config key, and no environment variable — the
send-mode decision is unconditional.

The set of tags recognised as HTML is defined in `telegram_markdown.py`
(`<b>`, `<i>`, `<code>`, `<pre>`, `<a>`, `<tg-spoiler>`, `<blockquote>`).

## Troubleshooting

### Literal `<b>` tags visible in a reply

**Symptom:** a reply renders `<b>text</b>` as plain text.

**Cause:** the reply did not take the HTML send path.

**Check, in order:**

1. Is the tag well-formed and balanced? `has_html_tags()` rejects
   `<b>unclosed`, `<notasupportedtag>`, and crossed nesting. A reply with
   `<b>` but no `</b>` stays MarkdownV2 and will show literal tags.
2. Is the markup inside a code span or fenced code block? That is
   intentionally not HTML.
3. Is it a prose comparison — `a < b`, `5<10`? Also intentionally not HTML.

### "The fix says the escaper was wrong — should I add `<` to the regex?"

**No.** This is the trap AC4 exists to close. `<` is **not** a Telegram
MarkdownV2 reserved character, so the escaper must not escape it. And escaping
it anyway would not fix the symptom: `<\>Bold<\/\>` is still literal tags in
the chat. The fix is the **send-mode decision**, not the escaper. The note
beside `_MDV2_ESCAPE_RE` in `telegram_markdown.py` says this; the behaviour
is pinned by `TestEscaperAloneCannotFixTheDefect`.

### A probe fails with `AttributeError: 'NoneType' object has no attribute 'HTML'`

`ParseMode` is bound lazily and only when the `telegram` SDK is importable.
The repo `.venv` (`hermes-agent/.venv`) does **not** carry the SDK — it is
installed in the per-install environment venvs under
`~/.hermes/installs/<id>/environments/<env>/venv/`. Run the probe with that
interpreter, or the adapter's `ParseMode` will be `None`.

### Prose is being mangled by HTML mode

`has_html_tags()` is strict by design. If a legitimate prose case is being
mis-detected, the detection rule — not the escape logic — is what to change,
and the change must be accompanied by a test in
`tests/gateway/test_telegram_html_send_format.py`.

## Dependencies

- `python-telegram-bot` — supplies `telegram.constants.ParseMode`. Installed
  in the per-install environment venvs, not the repo `.venv`.
- `plugins/platforms/telegram/telegram_markdown.py` — owns detection and
  escaping.
- `plugins/platforms/telegram/adapter.py` — `format_for_send()`, chunking,
  and the send path.
- `plugins/platforms/telegram/standalone.py` — the standalone/tool send path;
  shares `_telegram_format()` so the two paths cannot diverge.
- `tools/send_message_senders.py` — the tool send path seam.
- `~/.hermes/scripts/md2html.py` — Markdown-to-HTML converter for scripts
  that post HTML directly; `--check` exits non-zero on HTML source.
- `~/.hermes/scripts/tg_post.sh` — direct HTML-mode Bot API posting helper.

## See Also

- `docs/wiki/services/telegram-bot-identity-profile-scoped.md` — profile-scoped
  bot token resolution (the other Telegram identity defect).
- `docs/wiki/services/telegram-queued-update-redelivery.md` — Telegram update
  redelivery.
- `~/.hermes/skills/workflow/telegram-markdown-legacy-parse-errors/SKILL.md` —
  path-specific Telegram formatting guidance; distinguishes direct HTML API
  posting, gateway replies, and `tg_post.sh`.
- `~/.hermes/skills/infrastructure/unifi-daily-report/SKILL.md` — HTML usage
  scoped explicitly to its direct Bot API path.
- Source cards: `t_4b28dbb7` (root cause), `t_313b915e` (this card).
- Fork PR #8 (commit `e5df946e985`) — the original fix, superseded by
  `69d50c611a7`; **do not cherry-pick**.
