# SpeakType

**Global voice input for Linux.** Press a hotkey, speak naturally, press it again —
your words land as clean text in whatever window you were typing in. An
open-source, bring-your-own-key alternative to Typeless / Wispr Flow, built on
the local [VoCoType](https://www.nextscene.cn/) offline ASR engine.

![recording overlay](docs/overlay.png)

- **Dictate anywhere** — the window holding *real* keyboard focus at record start is captured with `XGetInputFocus` (not the stale `_NET_ACTIVE_WINDOW`), given focus back at paste time, and then pasted with the right key: Ctrl+V normally, Ctrl+Shift+V in terminals (WM_CLASS read via Xlib).
- **Stop or scrap it** — the same hotkey finishes and transcribes; **Esc while recording cancels** — the clip is thrown away with no ASR, no polish, no paste and no history entry (a passive X11 grab, so it never steals focus). A stop can never bounce back into a new recording: toggles are serialized with a lock, a stray repeat inside the cooldown is dropped, and nothing can start while the previous clip is still being transcribed.
- **Live feedback you can trust** — floating card with timer, mic level meter, and streaming live subtitles while you speak; after you stop it shows *transcribing → polishing 3/6 → typed 214 chars / noise ignored / failed*, so "I talked for a minute and nothing happened" can't sneak up on you.
- **AI polish, BYOK** — plug any OpenAI-compatible endpoint (DeepSeek, Groq, SiliconFlow, Ollama, …). Three levels of tidying (fillers, punctuation, homophones, paragraphing) behind a faithfulness guard: an edit that turns your dictation into a summary, invents text, or talks back is discarded and the cleaned transcript is used. Even with the LLM off, local cleaning removes fillers, stutter and duplicated clauses.
- **Nothing is lost** — the transcript is written to history *before* the paste, so a paste failure can't swallow your words; the text also stays on the clipboard afterwards for a manual Ctrl+V.
- **Learns your words, safely** — fix a word after the paste and copy it again: the wrong→right pair is learned. Tiny single-spot fixes go live at once; scattered rewrites stay candidates until they recur. Passwords/tokens/card numbers are never learned, single-character rules are never auto-applied, and every entry can be enabled, disabled, or deleted in settings (with a hit counter showing what it actually fixed).
- **Original audio kept** — every dictation keeps its raw WAV (last 300 by default). Each history row has a small audio icon that downloads the clip to your Downloads folder; the detail pane has an Audio button too. Can be turned off in settings.
- **History, newest first** — the latest dictation sits on top. `Polish` re-runs your LLM on the selected entry (display only, the stored text is untouched) and `Copy` puts it on the clipboard.
- **One window** — history + settings in a single tabbed window.

| history | settings |
|---|---|
| ![history](docs/history.png) | ![settings](docs/settings.png) |

## Requirements

- Linux, X11 (GNOME tested)
- Python 3.8+ with **PyGObject** (`python3-gi` / GTK 3) and, for the overlay,
  **tkinter** — the app auto-detects which interpreter has which, and installers
  pick the right one per window
- `pipewire` (`pw-record`), `xdotool`, `xclip`, `notify-send`
- A running **VoCoType** engine (v5.0.9, unix-socket mode) for offline ASR

## Quick start

```bash
git clone https://github.com/musofan/speaktype.git
cd speaktype
python3 speaktype.py install     # installs wrappers + GNOME hotkeys
python3 speaktype.py test -s 4   # record 4s, transcribe, print — health check
python3 speaktype.py micdiag    # record 4s, report mic levels + health, no ASR
```

Default hotkeys (change them in the settings tab, then *Apply hotkeys*):

| action | default |
|---|---|
| start recording | `F9` |
| stop recording | `F9` again, or `Esc` |
| history + settings window | `Super+F9` (alt: `Ctrl+Alt+H`) |
| settings window | `Ctrl+Alt+S` |

`install` retires any legacy bindings that share those keys — two handlers on one
key is exactly how a stop turns into a fresh recording.

> Esc is grabbed only while a recording is in progress; the grab is released the
> moment it ends, so Esc behaves normally in every other app.

## Speech recognition

Two engines, automatic fallback:

1. **Google AI Studio** (`gemini-helium` or any Audio-modality model) — the
   primary ASR when configured. One `generateContent` call carries both the
   audio and a faithful-transcription prompt, so transcription + polish happen
   in a single round-trip. The request goes through your local Clash proxy
   (`http://127.0.0.1:7897`) by default; override with `gemini.proxy`.
2. **VoCoType** (local FunASR, unix socket) — the fallback. Used when Gemini
   is disabled, has no API key, or errors (network down, rate-limited, bad
   key). Everything continues to work offline.

Set it up:

```bash
export GEMINI_API_KEY=AIza…      # never written to disk
python3 speaktype.py test -s 4    # should log "gemini: N chars in X.Xs"
```

or put the key in `~/.config/speaktype/settings.json` under `gemini.api_key`.

Tunables under `settings.json → gemini`: `model`, `proxy`, `timeout`.

## BYOK: your own LLM for polishing

Settings → **AI polish (BYOK)**. Pick a preset (DeepSeek, OpenAI, Groq,
SiliconFlow, Ollama…) or *custom*, paste a Base URL + model, and either save the
key locally or export it:

```bash
export SPEAKTYPE_API_KEY=sk-…      # preferred; never written to disk
```

Keys live in `~/.config/speaktype/settings.json` (never committed) or in the
environment. `Test LLM connection` in the settings tab round-trips a real
request so you know it works before dictating.

### Polish strategy: tidy, never rewrite

Three levels in settings — light (fillers, repetition, punctuation only),
standard (plus sentence/paragraph breaks and obvious homophone fixes) and deep
(plus topic paragraphs for long dictation, reusing the speaker's own sentences).

Every level runs behind a **faithfulness guard**: a reply that is 45% shorter
than the transcript (i.e. a summary), 60% longer, contains assistant chatter
("Here is…", "希望对你有帮助"), or introduces more than 25% characters the
speaker never said is thrown away and the locally cleaned text is used. It will
never hand you a summary of your own dictation.

Local cleaning runs with the LLM switched off too: fillers, stutter, duplicated
clauses and punctuation. Real words (看看/谢谢/刚刚) are protected.

Optional **key points** appends 3–5 bullets — taken only from the text — for
dictations over 400 characters. Tunables under `settings.json → llm`:
`polish_level`, `gist`, `single_shot_chars` (≤900 chars go in one request so
cross-sentence structure survives), `chunk_chars`, `timeout`.

**Model choice.** Thinking models (Gemini-style) spend tokens on internal
reasoning, so keep `max_tokens` generous — with a small budget they return an
empty body. The client detects that (`finish_reason=length`, no content), retries
with a doubled budget, then splits the text in half, and only then falls back to
the locally cleaned transcript. `retry` and `timeout` are configurable.

**Low-latency polish (why dictation never hangs).** Polish never blocks the paste:

- `polish_deadline_ms` (default 12000): paste the locally cleaned text once the
  deadline passes, polished or not;
- `hedge_ms` (default 3000) + `fallback_model` (default `deepseek-flash`): if the
  primary model stays silent past the grace period, a fast model is raced in
  parallel and the first answer wins — a stalled gateway never slows dictation
  down. `deepseek-flash` is the measured choice: ~7s on a 227-char sample with
  full polish (RTL8153 correction + structure + gist), where
  sensenova-6.8-flash timed out at 30s on the same text;
- when the deadline fires first, a detached `bg-polish` child finishes the job,
  rewrites the history entry, and puts the polished text on the clipboard if (and
  only if) the clipboard still holds the cleaned version — your active window is
  never touched;
- `min_chars` (default 12): tiny utterances skip the LLM entirely.

## Single file, no dependencies

Everything — ASR client, LLM polish, paste engine, overlay, history, settings,
hotkey installer — is one ~1400-line `speaktype.py` with a stdlib-only import
surface (PyGObject/tkinter are imported lazily per window):

```bash
python3 speaktype.py --help
# record | overlay | history | settings | install | test | micdiag | version
```

## Configuration

`~/.config/speaktype/settings.json` (auto-created from defaults; a legacy
`~/.config/vocotype/config.json` and its history are migrated on first run).

```json
{
  "language": "zh",
  "font_scale": 1.0,
  "hotkeys": {"record": "F9", "history": "<Super>F9", "settings": "<Control><Alt>s"},
  "llm": {"enabled": true, "provider": "custom", "base_url": "…/v1",
           "model": "deepseek-flash", "max_tokens": 8192, "chunk_chars": 250, "workers": 6},
  "asr": {"socket": "/run/user/1000/vocotype-fcitx5.sock", "sample_rate": 16000}
}
```

- **Font size** — the `− / +` stepper rescales every window (75%–200%), live.
- **Language** — UI strings switch between 中文 / English on save.

## Known quirks (documented, not hidden)

- Some GNOME/mutter sessions never map client windows; SpeakType sets
  `override-redirect` at realize time so panels always show. Consequence: the
  panels take mouse input but may not receive keyboard focus — delete/copy are
  one click away for that reason.
- Tk on some distros only exposes ~47 X core fonts (no Noto). The overlay
  probes `tkfont.families()` and picks the first CJK-capable family
  (`song ti`, `Noto Sans CJK SC`, …) so Chinese never renders as tofu.
- Paste keeps the dictated text on the clipboard *on purpose*: restoring the
  old clipboard means a manual Ctrl+V pastes stale content.

## License

MIT — see [LICENSE](LICENSE). Not affiliated with Typeless or VoCoType;
VoCoType is a product of NeXT-Scene.

For the change history and lessons learned, see [CHANGELOG.md](CHANGELOG.md).
