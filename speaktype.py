#!/usr/bin/env python3
"""
SpeakType — Global voice input for Linux (X11).

Press a hotkey, speak, press again: your speech is transcribed, optionally
polished by your own LLM (BYOK), and pasted into whatever window had focus.

Engine: VoCoType (local, offline ASR via unix socket + streaming preview).
UI: GTK3 (history viewer / settings) + tkinter (recording overlay).

Subcommands:
  record     hotkey entry: toggle start/stop recording (called by the wrapper)
  overlay    show the recording overlay (auto-invoked by `record`)
  history    open the history viewer (copy / delete entries)
  settings   open the settings window (font size, hotkeys, language, LLM)
  install    install launchers + GNOME custom keybindings from settings
  test       record N seconds, transcribe, print (no paste)
  version    print version
"""
__version__ = "1.0.0"

import argparse
import array
import base64
import json
import os
import re
import socket
import subprocess
import sys
import time
import wave
from concurrent.futures import ThreadPoolExecutor

# ----------------------------------------------------------------------------
# Paths
# ----------------------------------------------------------------------------
APP = "speaktype"

def _home(*p):
    return os.path.join(os.path.expanduser("~"), *p)

CONFIG_DIR = os.environ.get("XDG_CONFIG_HOME", _home(".config"))
DATA_DIR = os.environ.get("XDG_DATA_HOME", _home(".local", "share"))
CONFIG_FILE = os.path.join(CONFIG_DIR, APP, "settings.json")
HIST_DIR = os.path.join(DATA_DIR, APP)
HIST_FILE = os.path.join(HIST_DIR, "history.tsv")
LAST_FILE = os.path.join(HIST_DIR, "last.txt")

RUN_DIR = "/tmp"
STATE_FILE = os.path.join(RUN_DIR, f"{APP}-rec.state")
WAV_FILE = os.path.join(RUN_DIR, f"{APP}-rec.wav")
PID_FILE = os.path.join(RUN_DIR, f"{APP}-rec.pid")
START_FILE = os.path.join(RUN_DIR, f"{APP}-rec.start")
PROG_FILE = os.path.join(RUN_DIR, f"{APP}-rec.progress")
TARGET_FILE = os.path.join(RUN_DIR, f"{APP}-rec.target")
STOP_FILE = os.path.join(RUN_DIR, f"{APP}-rec.stopped")   # cooldown after a stop
BUSY_FILE = os.path.join(RUN_DIR, f"{APP}-rec.busy")     # transcription in progress
ESC_PID_FILE = os.path.join(RUN_DIR, f"{APP}-rec.esc.pid")
LOCK_FILE = os.path.join(RUN_DIR, f"{APP}-rec.lock")
CALLS_LOG = os.path.join(RUN_DIR, f"{APP}-calls.log")
MAIN_LOG = os.path.join(RUN_DIR, f"{APP}.log")

DEBOUNCE_MS = 1200      # swallow key auto-repeat
STOP_COOLDOWN_MS = 1200  # after a stop, ignore a "start" this soon (a repeat of the
                         # stop key); the real anti-restart guard is BUSY below —
                         # never start while the previous clip is being transcribed

# xdotool/xclip (unpacked, no root) — auto-discovered
XDO_ROOT = _home(".local", "opt", "xdotool")

# ----------------------------------------------------------------------------
# Config (with BYOK LLM presets)
# ----------------------------------------------------------------------------
LLM_PRESETS = {
    "deepseek":     {"base_url": "https://api.deepseek.com/v1", "model": "deepseek-chat"},
    "sensenova":    {"base_url": "https://www.nextscene.cn/llm/v1", "model": "sensenova-6.8-flash"},
    "openai":       {"base_url": "https://api.openai.com/v1", "model": "gpt-4o-mini"},
    "groq":         {"base_url": "https://api.groq.com/openai/v1", "model": "llama-3.1-8b-instant"},
    "siliconflow":  {"base_url": "https://api.siliconflow.cn/v1", "model": "Qwen/Qwen2.5-7B-Instruct"},
    "ollama":       {"base_url": "http://127.0.0.1:11434/v1", "model": "qwen2.5:7b"},
    "custom":       {"base_url": "", "model": ""},
}

DEFAULT_CONFIG = {
    "version": __version__,
    "language": "zh",                      # zh | en
    "font_scale": 1.0,                     # 0.75 / 1.0 / 1.25 / 1.5
    "hotkeys": {
        "record": "F9",                    # toggle record
        "history": "<Super>F9",            # history viewer
        "history_alt": "<Control><Alt>h",
        "settings": "<Control><Alt>s",     # settings window
    },
    "llm": {                               # BYOK — OpenAI-compatible
        "enabled": True,
        "provider": "sensenova",
        "base_url": "",
        "api_key": "",                     # prefer env SPEAKTYPE_API_KEY
        "model": "",
        "max_tokens": 8192,
        "temperature": 0,
        "chunk_chars": 250,
        "workers": 6,
    },
    "asr": {
        "socket": "/run/user/1000/vocotype-fcitx5.sock",
        "sample_rate": 16000,
    },
    "paste": {
        "keep_clipboard": True,            # do NOT restore old clipboard after paste
        "activate_target": True,           # re-focus the window that had focus at record start
    },
    "noise_guard": True,
}

_LEGACY_VOCOTYPE = os.path.join(CONFIG_DIR, "vocotype", "config.json")
_LEGACY_HIST = os.path.join(DATA_DIR, "vocotype", "history.tsv")


def _migrate_history():
    """Import the old VoCoType frontend history once, so nothing is lost."""
    try:
        if os.path.exists(HIST_FILE) or not os.path.exists(_LEGACY_HIST):
            return
        os.makedirs(HIST_DIR, exist_ok=True)
        with open(_LEGACY_HIST, encoding="utf-8") as src, \
             open(HIST_FILE, "w", encoding="utf-8") as dst:
            dst.write(src.read())
        _log(f"migrated history from {_LEGACY_HIST}")
    except Exception as e:
        _log(f"history migration failed: {e}")


def load_config():
    """Read settings.json; migrate from the legacy vocotype config when found."""
    cfg = json.loads(json.dumps(DEFAULT_CONFIG))  # deep copy
    _migrate_history()
    src = CONFIG_FILE
    if os.path.exists(src):
        try:
            with open(src, encoding="utf-8") as f:
                user = json.load(f)
            _deep_merge(cfg, user)
        except Exception as e:
            _log(f"config load failed: {e}")
    elif os.path.exists(_LEGACY_VOCOTYPE):
        try:  # migrate legacy slm (VoCoType <= 5.0.9 shipped slm config)
            with open(_LEGACY_VOCOTYPE, encoding="utf-8") as f:
                legacy = json.load(f)
            slm = legacy.get("slm", {})
            if slm.get("endpoint"):
                cfg["llm"].update({
                    "enabled": bool(slm.get("enabled", True)),
                    "provider": "custom",
                    "base_url": slm.get("endpoint", ""),
                    "model": slm.get("model", ""),
                    "max_tokens": slm.get("max_tokens", 8192),
                })
                key = slm.get("api_key", "")
                if key:
                    os.environ.setdefault("SPEAKTYPE_API_KEY", key)
            _log("migrated LLM config from legacy vocotype config")
        except Exception as e:
            _log(f"legacy migration failed: {e}")
    return cfg


def save_config(cfg):
    os.makedirs(os.path.dirname(CONFIG_FILE), exist_ok=True)
    with open(CONFIG_FILE, "w", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=2)


def _deep_merge(base, extra):
    for k, v in (extra or {}).items():
        if isinstance(v, dict) and isinstance(base.get(k), dict):
            _deep_merge(base[k], v)
        else:
            base[k] = v


def _log(msg):
    try:
        with open(MAIN_LOG, "a", encoding="utf-8") as f:
            f.write(f"{time.strftime('%F %T')} {msg}\n")
    except Exception:
        pass


# ----------------------------------------------------------------------------
# i18n (zh / en) — all UI strings
# ----------------------------------------------------------------------------
_STR = {
    # overlay / recording
    "rec_title":     {"zh": "录音中 · {key} 或 Esc 结束", "en": "Recording · {key} or Esc to finish"},
    "rec_hint":      {"zh": "对着麦克风说话，文字会实时显示", "en": "Speak into the mic — live text appears here"},
    "rec_died":      {"zh": "录音进程异常终止，请再按一次 {key}", "en": "Recorder died — press {key} again"},
    "st_asr":        {"zh": "转写中…", "en": "Transcribing…"},
    "st_asr_sub":    {"zh": "正在识别你说的内容", "en": "Recognizing your speech"},
    "st_polish":     {"zh": "AI 润色中 {d}/{t}", "en": "Polishing {d}/{t}"},
    "st_polish_sub": {"zh": "正在优化文字和标点", "en": "Cleaning up text and punctuation"},
    "st_ok":         {"zh": "已输入 {n} 字", "en": "Typed {n} chars"},
    "st_ok_sub":     {"zh": "文字已粘贴到当前窗口", "en": "Pasted into the focused window"},
    "st_noise":      {"zh": "环境噪音，已忽略", "en": "Background noise — ignored"},
    "st_noise_sub":  {"zh": "没检测到清晰语音，这次没有粘贴", "en": "No clear speech detected, nothing pasted"},
    "st_empty":      {"zh": "未识别到语音", "en": "No speech recognized"},
    "st_empty_sub":  {"zh": "这次没有粘贴，请再说一次", "en": "Nothing pasted — try again"},
    "st_error":      {"zh": "识别失败", "en": "Recognition failed"},
    # viewer
    "v_title":       {"zh": "语音识别历史", "en": "Voice input history"},
    "v_hint":        {"zh": "双击或回车复制    Delete 删除    Esc 关闭", "en": "Double-click/Enter copy   Delete removes   Esc closes"},
    "v_close":       {"zh": "关闭", "en": "Close"},
    "v_delete":      {"zh": "删除选中", "en": "Delete selected"},
    "v_copied":      {"zh": "已复制 {n} 字（{ts}），现在可以 Ctrl+V 粘贴", "en": "Copied {n} chars ({ts}) — Ctrl+V to paste"},
    "v_deleted":     {"zh": "已删除一条（{ts}），还剩 {n} 条", "en": "Deleted one ({ts}), {n} left"},
    "v_empty":       {"zh": "（暂无历史记录）", "en": "(no history yet)"},
    "v_tab":         {"zh": "历史", "en": "History"},
    "s_tab":         {"zh": "设置", "en": "Settings"},
    "m_title":       {"zh": "SpeakType 语音输入", "en": "SpeakType voice input"},
    "s_hk_applied":  {"zh": "快捷键已注册生效", "en": "Hotkeys registered"},
    # settings
    "s_title":       {"zh": "SpeakType 设置", "en": "SpeakType Settings"},
    "s_general":     {"zh": "常规", "en": "General"},
    "s_font":        {"zh": "字体大小", "en": "Font size"},
    "s_font_hint":    {"zh": "所有窗口立即生效", "en": "Applies to all windows immediately"},
    "s_lang":        {"zh": "语言 / Language", "en": "Language / 语言"},
    "s_hotkeys":     {"zh": "快捷键", "en": "Hotkeys"},
    "s_hk_record":   {"zh": "开始/停止录音", "en": "Start/stop recording"},
    "s_hk_history":  {"zh": "历史记录", "en": "History"},
    "s_hk_settings": {"zh": "设置", "en": "Settings"},
    "s_hk_hint":     {"zh": "点击输入框后按下想要的组合键", "en": "Click a field, then press the combo you want"},
    "s_hk_apply":    {"zh": "应用快捷键", "en": "Apply hotkeys"},
    "s_llm":         {"zh": "AI 润色（BYOK）", "en": "AI polish (BYOK)"},
    "s_llm_enable":  {"zh": "启用 LLM 润色", "en": "Enable LLM polishing"},
    "s_llm_provider":{"zh": "提供商", "en": "Provider"},
    "s_llm_base":    {"zh": "Base URL（OpenAI 兼容）", "en": "Base URL (OpenAI-compatible)"},
    "s_llm_model":   {"zh": "模型", "en": "Model"},
    "s_llm_key":     {"zh": "API Key（留空=用环境变量 SPEAKTYPE_API_KEY）", "en": "API key (blank = env SPEAKTYPE_API_KEY)"},
    "s_llm_note":    {"zh": "key 只存本机 settings.json，绝不随仓库发布", "en": "Key stays in local settings.json, never committed"},
    "s_test":        {"zh": "测试 LLM 连通", "en": "Test LLM connection"},
    "s_save":        {"zh": "保存", "en": "Save"},
    "s_cancel":      {"zh": "取消", "en": "Cancel"},
    "s_saved":       {"zh": "已保存。快捷键需点「应用快捷键」生效。", "en": "Saved. Click 'Apply hotkeys' to register shortcuts."},
    "s_asr":         {"zh": "语音引擎（VoCoType socket）", "en": "ASR engine (VoCoType socket)"},
    # misc
    "noise_skip":    {"zh": "识别到疑似噪音，不粘贴", "en": "noise-like input, not pasted"},
}


def tr(cfg, key_, **kw):
    lang = cfg.get("language", "zh")
    s = _STR.get(key_, {}).get(lang) or _STR.get(key_, {}).get("zh", key_)
    return s.format(**kw) if kw else s


# ----------------------------------------------------------------------------
# ASR engine (VoCoType core socket)
# ----------------------------------------------------------------------------
def _sock(cfg):
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(90)
    s.connect(cfg["asr"]["socket"])
    return s


def _sock_call(cfg, obj, timeout=10):
    """One request per connection (streaming sessions bind to one connection)."""
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(timeout)
    try:
        s.connect(cfg["asr"]["socket"])
        s.sendall((json.dumps(obj) + "\n").encode())
        buf = b""
        while b"\n" not in buf:
            d = s.recv(65536)
            if not d:
                break
            buf += d
    finally:
        s.close()
    line = buf.split(b"\n")[0]
    return json.loads(line) if line.strip() else {}


def transcribe_file(cfg, wav):
    """Send the finished wav to the engine, return raw text."""
    r = _sock_call(cfg, {"type": "transcribe", "audio_path": wav,
                         "session_id": "speaktype"}, timeout=120)
    return (r.get("raw_text") or "").strip()


def preview_start(cfg):
    try:
        r = _sock_call(cfg, {"type": "asr_preview_start",
                             "sample_rate": cfg["asr"]["sample_rate"]})
        if r.get("success"):
            return r.get("session_id")
    except Exception:
        pass
    return None


def preview_feed(cfg, sid, pcm_bytes):
    r = _sock_call(cfg, {"type": "asr_preview_feed",
                         "pcm16": base64.b64encode(pcm_bytes).decode(),
                         "session_id": sid, "is_final": False})
    return (r.get("text") or "").strip()


def engine_alive(cfg):
    try:
        s = _sock(cfg)
        s.close()
        return True
    except Exception:
        return False


def is_noise(text):
    """Noise guard: no CJK and very few unique chars (ASR noise like 'the the')."""
    if not text:
        return True
    if re.search(r"[一-鿿]", text):
        return False
    uniq = set(ch for ch in text if not ch.isspace() and ch not in "，。！？,.!?")
    return len(uniq) < 5


# ----------------------------------------------------------------------------
# LLM polish (BYOK, OpenAI-compatible, chunked parallel)
# ----------------------------------------------------------------------------
POLISH_PROMPT = {
    "zh": "你是语音输入润色助手。只做最小修改：去口语词、补标点、修错别字。不要增删信息，不要解释，直接输出润色后的文本。",
    "en": "You polish voice-dictation text. Minimal edits only: remove filler words, fix punctuation and typos. Do not add or drop information. Output only the polished text.",
}


def _llm_key(cfg):
    return os.environ.get("SPEAKTYPE_API_KEY") or cfg["llm"].get("api_key", "")


def _chat_url(cfg):
    base = cfg["llm"]["base_url"].rstrip("/")
    # tolerate a full endpoint already pasted (ends with /chat/completions)
    if base.endswith("/chat/completions"):
        return base
    return base + "/chat/completions"


def llm_polish_one(cfg, text):
    import urllib.request
    payload = {
        "model": cfg["llm"]["model"],
        "messages": [
            {"role": "system", "content": POLISH_PROMPT.get(cfg.get("language", "zh"), POLISH_PROMPT["zh"])},
            {"role": "user", "content": text},
        ],
        "temperature": cfg["llm"].get("temperature", 0),
        "max_tokens": cfg["llm"].get("max_tokens", 8192),
        "stream": False,
    }
    req = urllib.request.Request(
        _chat_url(cfg), data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json",
                 "Authorization": "Bearer " + _llm_key(cfg)})
    r = json.loads(urllib.request.urlopen(req, timeout=60).read())
    return r["choices"][0]["message"].get("content", "").strip()


def split_chunks(text, limit):
    """Split on sentence boundaries, keep chunks <= limit chars."""
    if len(text) <= limit:
        return [text]
    sents = re.split(r"(?<=[。！？；!?\n])", text)
    chunks, cur = [], ""
    for s in sents:
        if not s:
            continue
        if len(cur) + len(s) > limit and cur:
            chunks.append(cur)
            cur = s
        else:
            cur += s
    if cur:
        chunks.append(cur)
    out = []
    for c in chunks:
        if len(c) <= limit * 2:
            out.append(c)
        else:
            out.extend(c[i:i + limit] for i in range(0, len(c), limit))
    return out


def polish(cfg, text, progress_cb=None):
    """Chunked parallel polish; a failed chunk falls back to its raw text."""
    llm = cfg["llm"]
    if not (llm.get("enabled") and llm.get("base_url") and llm.get("model") and _llm_key(cfg)):
        return text
    if not text:
        return text
    chunks = split_chunks(text, llm.get("chunk_chars", 250))
    results = [None] * len(chunks)
    done = [0]

    def work(i, ch):
        try:
            results[i] = llm_polish_one(cfg, ch)
        except Exception as e:
            _log(f"polish chunk {i} failed: {e}")
            results[i] = ch
        done[0] += 1
        if progress_cb:
            progress_cb(done[0], len(chunks))

    if len(chunks) == 1:
        work(0, chunks[0])
    else:
        with ThreadPoolExecutor(max_workers=min(llm.get("workers", 6), len(chunks))) as ex:
            for i, ch in enumerate(chunks):
                ex.submit(work, i, ch)
            ex.shutdown(wait=True)
    return "".join(r or "" for r in results).strip() or text


def llm_test(cfg):
    """Round-trip test for the settings window. Returns (ok, message)."""
    try:
        out = llm_polish_one(cfg, "你好这是一个测试 hello this is a test")
        return True, out[:60] or "(empty reply)"
    except Exception as e:
        return False, f"{type(e).__name__}: {e}"


# ----------------------------------------------------------------------------
# Paste (xdotool + xclip)
# ----------------------------------------------------------------------------
TERMINALS = ("terminal", "konsole", "xterm", "alacritty", "kitty", "wezterm",
             "foot", "tilix", "terminator", "xfce4-term", "guake", "yakuake", "hyper")


def _bin(name):
    for p in (os.path.join(XDO_ROOT, "usr", "bin", name), name):
        if os.path.exists(p) or subprocess.run(["sh", "-c", f"command -v {p}"],
                                               capture_output=True).returncode == 0:
            if os.path.exists(p):
                return p
    return name


def _env():
    e = dict(os.environ)
    e.setdefault("DISPLAY", ":0")
    e["LD_LIBRARY_PATH"] = (os.path.join(XDO_ROOT, "usr", "lib", "x86_64-linux-gnu")
                            + ":" + e.get("LD_LIBRARY_PATH", ""))
    return e


def _run(args, timeout=3):
    return subprocess.run(args, capture_output=True, text=True, timeout=timeout, env=_env())


def win_id():
    try:
        return _run([_bin("xdotool"), "getactivewindow"]).stdout.strip()
    except Exception:
        return ""


def win_class(wid):
    if not wid:
        return ""
    try:
        return _run([_bin("xdotool"), "getwindowclassname", wid]).stdout.strip().lower()
    except Exception:
        return ""


def win_name(wid):
    if not wid:
        return ""
    try:
        return _run([_bin("xdotool"), "getwindowname", wid]).stdout.strip()
    except Exception:
        return ""


def activate(wid, tries=5):
    if not wid:
        return False
    for _ in range(tries):
        try:
            if _run([_bin("xdotool"), "windowactivate", "--sync", wid]).returncode == 0:
                return True
        except Exception:
            pass
        time.sleep(0.1)
    return False


def clip_read():
    try:
        return subprocess.run([_bin("xclip"), "-selection", "clipboard", "-o"],
                              capture_output=True, timeout=3).stdout
    except Exception:
        return b""


def clip_write(data):
    """xclip forks and holds the selection — detach it from our pipes."""
    try:
        p = subprocess.Popen([_bin("xclip"), "-selection", "clipboard", "-i"],
                             stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL, start_new_session=True, env=_env())
        p.stdin.write(data)
        p.stdin.close()
        for _ in range(20):
            time.sleep(0.05)
            back = clip_read()
            if back == data:
                return True
        return False
    except Exception:
        return False


def type_text(text, cfg):
    """Clipboard + Ctrl+V into the window that had focus when recording started.
    Never restores the old clipboard: the text stays pasteable by hand."""
    xdo = _bin("xdotool")
    cur = win_id()
    print(f"[paste] focus id={cur} class={win_class(cur)} name={win_name(cur)!r}")
    target = ""
    try:
        target = open(TARGET_FILE).read().strip()
    except Exception:
        pass
    if cfg["paste"].get("activate_target", True) and target and target != cur:
        if activate(target):
            print(f"[paste] activated target {target} ({win_name(target)!r})")
            cls = win_class(target)
        else:
            target = ""
    if not target:
        target, cls = cur, win_class(cur)
    key = "ctrl+shift+v" if any(t in cls for t in TERMINALS) else "ctrl+v"
    if not clip_write(text.encode()):
        print("[paste] WARN clipboard write unverified")
    time.sleep(0.25)
    subprocess.run([xdo, "key", "--clearmodifiers", key], timeout=5,
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=_env())
    time.sleep(0.4)
    back = clip_read()
    ok = back == text.encode()
    print(f"[paste] {'OK' if ok else 'CHECK'} {len(text)} chars -> {win_name(target)!r} "
          f"(clipboard kept={'yes' if ok else 'no'})")
    return ok


# ----------------------------------------------------------------------------
# History
# ----------------------------------------------------------------------------
def history_append(text):
    try:
        os.makedirs(HIST_DIR, exist_ok=True)
        with open(HIST_FILE, "a", encoding="utf-8") as f:
            f.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')}\t{text}\n")
        with open(LAST_FILE, "w", encoding="utf-8") as f:
            f.write(text)
    except Exception as e:
        _log(f"history append failed: {e}")


def history_entries(limit=500):
    out = []
    if os.path.exists(HIST_FILE):
        for line in open(HIST_FILE, encoding="utf-8"):
            parts = line.rstrip("\n").split("\t", 1)
            if len(parts) == 2 and parts[1].strip():
                out.append([parts[0], parts[1]])
    return out[-limit:]


def history_rewrite(entries):
    try:
        os.makedirs(HIST_DIR, exist_ok=True)
        with open(HIST_FILE, "w", encoding="utf-8") as f:
            for ts, text in entries:
                f.write(f"{ts}\t{text}\n")
    except Exception as e:
        _log(f"history rewrite failed: {e}")


# ----------------------------------------------------------------------------
# progress protocol (read by the overlay)
# ----------------------------------------------------------------------------
def progress_write(stage, done=None, total=None):
    try:
        with open(PROG_FILE, "w") as f:
            f.write(stage if done is None else f"{stage}:{done}:{total}")
    except Exception:
        pass


def result_write(state, n=0):
    try:
        with open(PROG_FILE, "w") as f:
            f.write(f"result:{state}" + (f":{n}" if state == "ok" else ""))
    except Exception:
        pass


# --- PART2:UI ---

# ----------------------------------------------------------------------------
# Font scale helper
# ----------------------------------------------------------------------------
def _tk_cjk_font(root=None):
    """Pick a CJK-capable font that *this* tkinter build can actually see.

    Tk on some Linux builds only exposes X core fonts (no Noto), which renders
    CJK as tofu. Pass an existing Tk root when you have one — creating a second
    Tk() in the same process breaks the first one.
    """
    from tkinter import font as tkfont
    own = None
    try:
        if root is None:
            import tkinter as tk
            root = own = tk.Tk()
            root.withdraw()
        fams = {f.lower(): f for f in tkfont.families(root)}
        for cand in ("noto sans cjk sc", "noto sans sc", "wenquanyi micro hei",
                     "source han sans sc", "droid sans fallback",
                     "song ti", "fangsong ti", "mincho"):
            if cand in fams:
                return fams[cand]
    except Exception:
        pass
    finally:
        if own is not None:
            try:
                own.destroy()
            except Exception:
                pass
    return "song ti"


def ui_font_size(base, cfg):
    return max(8, int(round(base * float(cfg.get("font_scale", 1.0)))))


# ----------------------------------------------------------------------------
# Overlay (tkinter) — dark card with timer, VU meter, live subtitles, states
# ----------------------------------------------------------------------------
OVERLAY_W = 960
COL_BG, COL_FG, COL_DIM = "#202024", "#f5f5f7", "#9a9aa2"
COL_RED, COL_YEL, COL_GRN, COL_ORA = "#ff5f57", "#ffbd2e", "#28c840", "#ff9f0a"


def _pcm16_tail(path, frames=4800):
    try:
        w = wave.open(path)
        n = w.getnframes()
        w.setpos(max(0, n - frames))
        a = array.array("h", w.readframes(frames))
        w.close()
        return a
    except Exception:
        return None


def mic_level(wav):
    a = _pcm16_tail(wav)
    if a is None or not len(a):
        return 0.0
    peak = max(abs(min(a)), abs(max(a)))
    return min(1.0, ((peak / 32768.0) ** 0.5) * 4.5)


def run_overlay(cfg):
    import tkinter as tk
    T = lambda k, **kw: tr(cfg, k, **kw)
    key = cfg["hotkeys"]["record"]
    root = tk.Tk()
    root.overrideredirect(True)
    root.attributes("-topmost", True)
    root.configure(bg=COL_BG)
    fs = lambda b: ui_font_size(b, cfg)
    fam = _tk_cjk_font(root)

    inner = tk.Frame(root, bg=COL_BG, padx=18, pady=14)
    inner.pack(fill="both", expand=True)

    top = tk.Frame(inner, bg=COL_BG)
    top.pack(fill="x")
    dot = tk.Label(top, text="●", fg=COL_RED, bg=COL_BG, font=(fam, fs(18)))
    dot.pack(side="left")
    timer = tk.Label(top, text="00:00", fg=COL_RED, bg=COL_BG,
                     font=("DejaVu Sans Mono", fs(28), "bold"))
    timer.pack(side="left", padx=(8, 0))
    title = tk.Label(top, text=T("rec_title", key=key), fg=COL_FG, bg=COL_BG,
                     font=(fam, fs(17)))
    title.pack(side="left", padx=(12, 0))

    level_w = OVERLAY_W - 36
    canvas = tk.Canvas(inner, width=level_w, height=20, bg="#3a3a3f",
                       highlightthickness=0, bd=0)
    canvas.pack(fill="x", pady=(12, 4))
    bar = canvas.create_rectangle(0, 0, 0, 20, fill=COL_GRN, width=0)

    sub = tk.Label(inner, text=T("rec_hint"), fg=COL_DIM, bg=COL_BG, font=(fam, fs(14)))
    sub.pack(fill="x")

    partial = tk.Label(inner, text="", fg="#e0e0e0", bg=COL_BG, font=(fam, fs(19)),
                       wraplength=level_w, justify="left", anchor="w", height=3)
    partial.pack(fill="x", pady=(6, 0))

    result = tk.Label(inner, text="", fg=COL_DIM, bg=COL_BG, font=(fam, fs(14)))

    def alive():
        try:
            return os.path.exists(open(PID_FILE).read().strip()) or \
                (lambda p: subprocess.run(["kill", "-0", p], capture_output=True).returncode == 0)(int(open(PID_FILE).read().strip()))
        except Exception:
            return True

    def paint_recording():
        dur = os.path.getsize(WAV_FILE) / (cfg["asr"]["sample_rate"] * 2) if os.path.exists(WAV_FILE) else 0
        m, s = divmod(int(dur), 60)
        timer.config(text=f"{m:02d}:{s:02d}", fg=COL_RED)
        title.config(text=T("rec_title", key=key), fg=COL_FG)
        blink = (int(time.time() * 2) % 2) == 0
        dot.config(fg=COL_RED if blink else "#5a2020")
        lvl = mic_level(WAV_FILE)
        canvas.coords(bar, 0, 0, max(4, int(level_w * lvl)), 20)
        canvas.itemconfig(bar, fill=COL_GRN if lvl < .6 else (COL_YEL if lvl < .85 else COL_RED))

    def paint_stopped():
        dot.config(fg=COL_DIM)
        timer.config(fg=COL_DIM)
        canvas.coords(bar, 0, 0, 0, 20)
        prog = ""
        try:
            prog = open(PROG_FILE).read().strip()
        except Exception:
            pass
        if prog == "asr":
            title.config(text=T("st_asr"), fg=COL_YEL)
            sub.config(text=T("st_asr_sub"))
        elif prog.startswith("polish"):
            try:
                _, d, t = prog.split(":")
                title.config(text=T("st_polish", d=d, t=t), fg=COL_ORA)
            except Exception:
                title.config(text=T("st_polish", d="…", t="…"), fg=COL_ORA)
            sub.config(text=T("st_polish_sub"))
        elif prog.startswith("result:"):
            code = prog[7:]
            if code.startswith("ok"):
                n = code.split(":")[1] if ":" in code else ""
                title.config(text=T("st_ok", n=n), fg=COL_GRN)
                sub.config(text=T("st_ok_sub"))
            elif code == "noise":
                title.config(text=T("st_noise"), fg=COL_YEL)
                sub.config(text=T("st_noise_sub"))
            elif code == "empty":
                title.config(text=T("st_empty"), fg=COL_YEL)
                sub.config(text=T("st_empty_sub"))
            elif code.startswith("error"):
                msg = code.split(":", 1)[1] if ":" in code else ""
                title.config(text=T("st_error"), fg=COL_RED)
                sub.config(text=msg)
            else:
                title.config(text=T("st_ok", n=""), fg=COL_GRN)
            result.pack()
            return True
        return False

    def tick():
        if not root.winfo_exists():
            return
        try:
            if os.path.exists(STATE_FILE):
                paint_recording()
                if not alive():
                    result.config(text=T("rec_died", key=key), fg=COL_RED)
                    result.pack()
            else:
                if paint_stopped():
                    root.after(3000, root.destroy)
                    return
        except Exception:
            pass
        root.after(200, tick)

    inner.update_idletasks()
    h = inner.winfo_reqheight()
    sw = root.winfo_screenwidth()
    root.geometry(f"{OVERLAY_W}x{h}+{max(8, (sw - OVERLAY_W) // 2)}+8")
    tick()
    root.mainloop()


# ----------------------------------------------------------------------------
# GTK helpers (viewer + settings). Must use override-redirect on this session.
# ----------------------------------------------------------------------------
def _gtk():
    import gi
    gi.require_version("Gtk", "3.0")
    gi.require_version("Gdk", "3.0")
    from gi.repository import Gtk, Gdk, Pango, GLib
    return Gtk, Gdk, Pango, GLib


def _apply_css(provider_css):
    Gtk, Gdk, _, _ = _gtk()
    prov = Gtk.CssProvider()
    prov.load_from_data(provider_css.encode())
    Gtk.StyleContext.add_provider_for_screen(
        Gdk.Screen.get_default(), prov, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)


def _force_panel(win):
    """Make the GTK window visible on sessions where mutter won't map it.

    Some GNOME/mutter sessions never map client windows (Map State stays
    IsUnMapped). Setting override-redirect at realize time makes the client
    map the window itself, which always shows.
    """
    def on_realize(w):
        gw = w.get_window()
        if gw:
            gw.set_override_redirect(True)
    win.connect("realize", on_realize)
    win.set_keep_above(True)


def _screen_size():
    Gtk, Gdk, _, _ = _gtk()
    try:
        m = Gdk.Display.get_default().get_monitor(0)
        g = m.get_geometry()
        return g.width, g.height
    except Exception:
        s = Gdk.Screen.get_default()
        return s.get_width(), s.get_height()


def viewer_css(cfg):
    f = lambda b: int(round(b * float(cfg.get("font_scale", 1.0))))
    return f"""
    window {{ background: #ffffff; }}
    headerbar, .hdr {{ background: #e8e8ec; color: #111111; }}
    .title {{ font-size: {f(19)}pt; font-weight: bold; color: #111111; }}
    .hint  {{ font-size: {f(11)}pt; color: #666666; }}
    list {{ background: #f7f7fa; }}
    list row {{ padding: 6px 10px; }}
    list row label {{ font-size: {f(14)}pt; color: #111111; }}
    list row:selected {{ background: #0a5fd8; }}
    list row:selected label {{ color: #ffffff; }}
    textview, textview text {{ background: #f7f7fa; color: #111111; font-size: {f(16)}pt; }}
    .status {{ font-size: {f(11)}pt; color: #0a7d32; }}
    .delbtn {{ background: #d93025; color: #ffffff; font-size: {f(12)}pt; padding: 6px 16px; border-radius: 4px; }}
    .delbtn:hover {{ background: #b3261e; }}
    """


def build_history_page(cfg, win, nb):
    """History tab of the main window: list + preview + copy/delete."""
    Gtk, Gdk, Pango, GLib = _gtk()
    T = lambda k, **kw: tr(cfg, k, **kw)
    page = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)

    hint = Gtk.Label(label=T("v_hint"))
    hint.set_xalign(0)
    hint.get_style_context().add_class("hint")
    hint.set_margin_start(16)
    hint.set_margin_top(8)
    page.pack_start(hint, False, False, 0)

    paned = Gtk.Paned(orientation=Gtk.Orientation.HORIZONTAL)
    paned.set_position(470)
    page.pack_start(paned, True, True, 0)

    lst = Gtk.ListBox()
    lst.set_selection_mode(Gtk.SelectionMode.SINGLE)
    sw_l = Gtk.ScrolledWindow(); sw_l.add(lst)
    paned.pack1(sw_l, True, False)

    view = Gtk.TextView(); view.set_editable(False); view.set_cursor_visible(False)
    view.set_wrap_mode(Gtk.WrapMode.WORD_CHAR)
    view.set_left_margin(14); view.set_right_margin(14)
    view.set_top_margin(12); view.set_bottom_margin(12)
    sw_r = Gtk.ScrolledWindow(); sw_r.add(view)
    paned.pack2(sw_r, True, False)

    bot = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
    bot.set_margin_start(16); bot.set_margin_end(16); bot.set_margin_top(8); bot.set_margin_bottom(10)
    status = Gtk.Label(label=""); status.get_style_context().add_class("status"); status.set_xalign(0)
    bot.pack_start(status, True, True, 0)
    delbtn = Gtk.Button(label=T("v_delete")); delbtn.get_style_context().add_class("delbtn")
    bot.pack_end(delbtn, False, False, 0)
    page.pack_start(bot, False, False, 0)

    entries = history_entries()
    rows = []

    def reload_rows():
        for r in rows:
            lst.remove(r)
        rows.clear()
        if not entries:
            row = Gtk.ListBoxRow(); row.add(Gtk.Label(label=T("v_empty"))); lst.add(row); rows.append(row)
        for i, (ts, text) in enumerate(entries):
            one = " ".join(text.split())
            row = Gtk.ListBoxRow()
            lbl = Gtk.Label(label=f"{ts[5:16]}   {one[:34]}{'..' if len(one) > 34 else ''}")
            lbl.set_xalign(0); lbl.set_ellipsize(Pango.EllipsizeMode.END)
            row.add(lbl); row.idx = i; lst.add(row); rows.append(row)
        win.show_all()

    def sel_idx():
        r = lst.get_selected_row()
        return getattr(r, "idx", None) if r is not None else None

    def on_sel(_lb, row):
        if row is None or getattr(row, "idx", None) is None:
            return
        ts, text = entries[row.idx]
        view.get_buffer().set_text(f"[{ts}]  共{len(text)}字\n\n{text}")

    def on_copy(*_):
        i = sel_idx()
        if i is None: return
        ts, text = entries[i]
        cb = Gtk.Clipboard.get(Gdk.SELECTION_CLIPBOARD); cb.set_text(text, -1); cb.store()
        status.set_text(T("v_copied", n=len(text), ts=ts))

    def on_del(*_):
        i = sel_idx()
        if i is None or not entries: return
        ts, _t = entries[i]
        del entries[i]
        history_rewrite(entries)
        reload_rows(); view.get_buffer().set_text("")
        status.set_text(T("v_deleted", ts=ts, n=len(entries)))
        if rows and entries:
            lst.select_row(rows[min(i, len(entries) - 1)])

    def nav(step):
        if not entries: return
        i = sel_idx() or 0
        i = max(0, min(len(entries) - 1, i + step))
        lst.select_row(rows[i])

    def on_list_key(_w, ev):
        k = ev.keyval
        if k in (Gdk.KEY_Delete, Gdk.KEY_BackSpace): on_del(); return True
        if k in (Gdk.KEY_Return, Gdk.KEY_KP_Enter): on_copy(); return True
        if k == Gdk.KEY_Down: nav(1); return True
        if k == Gdk.KEY_Up: nav(-1); return True
        return False

    lst.connect("row-selected", on_sel)
    lst.connect("row-activated", on_copy)
    lst.connect("key-press-event", on_list_key)
    delbtn.connect("clicked", on_del)
    reload_rows()
    if rows and entries:
        lst.select_row(rows[0])
    return page


# --- PART3:SETTINGS ---

def _python_with(mods):
    """Find an interpreter that can import the given modules (gi, tkinter...)."""
    cands = [sys.executable, "/usr/bin/python3"]
    import glob
    cands += sorted(glob.glob(_home(".hermes", "tools", "python-*", "bin", "python3")), reverse=True)
    test = ";".join(f"import {m}" for m in mods)
    for c in cands:
        if not c or not os.path.exists(c):
            continue
        try:
            if subprocess.run([c, "-c", test], capture_output=True, timeout=10).returncode == 0:
                return c
        except Exception:
            continue
    return sys.executable


def settings_css(cfg):
    f = lambda b: int(round(b * float(cfg.get("font_scale", 1.0))))
    return f"""
    window {{ background: #ffffff; }}
    .hdr {{ background: #e8e8ec; }}
    .title {{ font-size: {f(17)}pt; font-weight: bold; color: #111111; }}
    .sect {{ font-size: {f(13)}pt; font-weight: bold; color: #0a5fd8; }}
    label {{ font-size: {f(11)}pt; color: #111111; }}
    entry {{ font-size: {f(11)}pt; }}
    button {{ font-size: {f(11)}pt; }}
    .hint {{ font-size: {f(9)}pt; color: #888888; }}
    .ok {{ font-size: {f(10)}pt; color: #0a7d32; }}
    .bad {{ font-size: {f(10)}pt; color: #c0392b; }}
    """


def accel_from_event(ev):
    """Build a GNOME accelerator string from a key-press event."""
    Gtk, Gdk, _, _ = _gtk()
    parts = []
    if ev.state & Gdk.ModifierType.CONTROL_MASK: parts.append("<Control>")
    if ev.state & Gdk.ModifierType.MOD1_MASK:   parts.append("<Alt>")
    if ev.state & Gdk.ModifierType.SHIFT_MASK:  parts.append("<Shift>")
    if ev.state & Gdk.ModifierType.SUPER_MASK:  parts.append("<Super>")
    name = Gdk.keyval_name(ev.keyval) or ""
    if not name or name in ("Control_L", "Control_R", "Alt_L", "Alt_R",
                            "Shift_L", "Shift_R", "Super_L", "Super_R",
                            "Meta_L", "ISO_Level3_Shift"):
        return None
    if len(name) == 1:
        name = name.lower()
    return "".join(parts) + name


def build_settings_page(cfg, win, nb):
    """Settings tab of the main window: font size, language, hotkeys, BYOK LLM."""
    Gtk, Gdk, Pango, GLib = _gtk()
    T = lambda k, **kw: tr(cfg, k, **kw)
    page = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)

    scroll = Gtk.ScrolledWindow()
    page.pack_start(scroll, True, True, 0)
    grid = Gtk.Grid(column_spacing=14, row_spacing=12, margin=20)
    scroll.add(grid)
    r = [0]

    def sect(text):
        lbl = Gtk.Label(label=text); lbl.set_xalign(0)
        lbl.get_style_context().add_class("sect")
        lbl.set_margin_top(10)
        grid.attach(lbl, 0, r[0], 3, 1); r[0] += 1

    def row(label, widget, hint=None):
        lbl = Gtk.Label(label=label); lbl.set_xalign(0)
        grid.attach(lbl, 0, r[0], 1, 1)
        grid.attach(widget, 1, r[0], 2, 1)
        r[0] += 1
        if hint:
            h = Gtk.Label(label=hint); h.set_xalign(0); h.get_style_context().add_class("hint")
            grid.attach(h, 1, r[0], 2, 1); r[0] += 1

    # ---- General: font size ----
    sect(T("s_general"))
    fs_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
    btn_minus = Gtk.Button(label="\u2212")
    fs_label = Gtk.Label(label=f"{int(cfg['font_scale']*100)}%")
    btn_plus = Gtk.Button(label="+")
    fs_box.pack_start(btn_minus, False, False, 0)
    fs_box.pack_start(fs_label, False, False, 0)
    fs_box.pack_start(btn_plus, False, False, 0)
    scale = [float(cfg.get("font_scale", 1.0))]
    STEPS = [0.75, 0.9, 1.0, 1.15, 1.3, 1.5, 1.75, 2.0]

    def set_scale(v):
        scale[0] = max(0.6, min(2.5, round(v, 2)))
        fs_label.set_text(f"{int(scale[0]*100)}%")

    btn_minus.connect("clicked", lambda *_: set_scale(
        [x for x in STEPS if x < scale[0] - 1e-6][-1] if any(x < scale[0] - 1e-6 for x in STEPS) else 0.6))
    btn_plus.connect("clicked", lambda *_: set_scale(
        [x for x in STEPS if x > scale[0] + 1e-6][0] if any(x > scale[0] + 1e-6 for x in STEPS) else 2.5))
    row(T("s_font"), fs_box, T("s_font_hint"))

    # ---- Language ----
    lang_combo = Gtk.ComboBoxText()
    lang_combo.append("zh", "中文")
    lang_combo.append("en", "English")
    lang_combo.set_active_id(cfg.get("language", "zh"))
    row(T("s_lang"), lang_combo)

    # ---- Hotkeys ----
    sect(T("s_hotkeys"))
    hk_entries = {}
    for key, label in (("record", T("s_hk_record")), ("history", T("s_hk_history")),
                       ("settings", T("s_hk_settings"))):
        e = Gtk.Entry(); e.set_text(cfg["hotkeys"].get(key, ""))
        e.set_width_chars(24)
        hk_entries[key] = e

        def capture(widget, ev, _k=key):
            a = accel_from_event(ev)
            if a:
                hk_entries[_k].set_text(a)
            return True
        e.connect("key-press-event", capture)
        row(label, e)
    hint = Gtk.Label(label=T("s_hk_hint")); hint.set_xalign(0)
    hint.get_style_context().add_class("hint")
    grid.attach(hint, 1, r[0], 2, 1); r[0] += 1
    apply_btn = Gtk.Button(label=T("s_hk_apply"))

    # ---- LLM (BYOK) ----
    sect(T("s_llm"))
    llm_on = Gtk.Switch(); llm_on.set_active(bool(cfg["llm"].get("enabled", True)))
    row(T("s_llm_enable"), llm_on)

    prov = Gtk.ComboBoxText()
    prov.append("", "\u2014")
    for name in LLM_PRESETS:
        prov.append(name, name)
    prov.set_active_id(cfg["llm"].get("provider", "custom") or "custom")
    base_e = Gtk.Entry(); base_e.set_text(cfg["llm"].get("base_url", "")); base_e.set_width_chars(48)
    model_e = Gtk.Entry(); model_e.set_text(cfg["llm"].get("model", "")); model_e.set_width_chars(28)
    key_e = Gtk.Entry(); key_e.set_visibility(False)
    key_e.set_placeholder_text("sk-\u2026")
    key_e.set_text(cfg["llm"].get("api_key", ""))

    def autofill(combo):
        pid = combo.get_active_id() or "custom"
        p = LLM_PRESETS.get(pid, {})
        if p.get("base_url"):
            base_e.set_text(p["base_url"])
        if p.get("model"):
            model_e.set_text(p["model"])
    prov.connect("changed", autofill)
    row(T("s_llm_provider"), prov)
    row(T("s_llm_base"), base_e)
    row(T("s_llm_model"), model_e)
    row(T("s_llm_key"), key_e, T("s_llm_note"))
    test_btn = Gtk.Button(label=T("s_test"))
    test_lbl = Gtk.Label(label=""); test_lbl.set_xalign(0)
    test_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
    test_box.pack_start(test_btn, False, False, 0)
    test_box.pack_start(test_lbl, False, False, 0)
    grid.attach(test_box, 1, r[0], 2, 1); r[0] += 1

    # ---- ASR ----
    sect(T("s_asr"))
    sock_e = Gtk.Entry(); sock_e.set_text(cfg["asr"].get("socket", "")); sock_e.set_width_chars(48)
    row("socket", sock_e)

    # ---- footer ----
    foot = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
    foot.set_margin_start(16); foot.set_margin_end(16); foot.set_margin_top(10); foot.set_margin_bottom(14)
    msg = Gtk.Label(label=""); msg.set_xalign(0)
    foot.pack_start(msg, True, True, 0)
    cancel = Gtk.Button(label=T("s_cancel")); cancel.connect("clicked", lambda *_: win.destroy())
    save = Gtk.Button(label=T("s_save"))
    foot.pack_end(save, False, False, 0)
    foot.pack_end(apply_btn, False, False, 0)
    foot.pack_end(cancel, False, False, 0)
    page.pack_start(foot, False, False, 0)

    def collect():
        new = json.loads(json.dumps(cfg))
        new["font_scale"] = scale[0]
        new["language"] = lang_combo.get_active_id() or "zh"
        for k, e in hk_entries.items():
            new["hotkeys"][k] = e.get_text().strip()
        new["llm"].update({
            "enabled": llm_on.get_active(),
            "provider": prov.get_active_id() or "custom",
            "base_url": base_e.get_text().strip(),
            "model": model_e.get_text().strip(),
            "api_key": key_e.get_text().strip(),
        })
        new["asr"]["socket"] = sock_e.get_text().strip()
        return new

    def do_test(*_):
        test_lbl.set_text("\u2026")
        ok, m = llm_test(collect())
        test_lbl.set_text(("OK: " + m) if ok else ("FAIL: " + m))
        test_lbl.get_style_context().add_class("ok" if ok else "bad")

    def do_apply_hk(*_):
        install(collect(), quiet=True)
        msg.set_text(T("s_hk_applied"))
        msg.get_style_context().add_class("ok")

    def do_save(*_):
        new = collect()
        save_config(new)
        cfg.clear(); cfg.update(new)
        _apply_css(_main_css(cfg))     # live font-size change in this window
        msg.set_text(T("s_saved"))
        msg.get_style_context().add_class("ok")
        install(new, quiet=True)       # keep wrappers/hotkeys in sync

    test_btn.connect("clicked", do_test)
    apply_btn.connect("clicked", do_apply_hk)
    save.connect("clicked", do_save)
    return page


def _main_css(cfg):
    f = lambda b: int(round(b * float(cfg.get("font_scale", 1.0))))
    nb_css = f"""
    notebook header {{ background: #e8e8ec; }}
    notebook tab {{ padding: 8px 18px; font-size: {f(12)}pt; }}
    notebook tab:checked {{ background: #ffffff; }}
    """
    return viewer_css(cfg) + settings_css(cfg) + nb_css


def run_main(cfg, tab="history"):
    """The single SpeakType window: history + settings as tabs."""
    Gtk, Gdk, Pango, GLib = _gtk()
    T = lambda k, **kw: tr(cfg, k, **kw)
    win = Gtk.Window(title=T("m_title"))
    win.set_default_size(1180, 800)
    win.set_decorated(False)
    _force_panel(win)
    _w, _h = _screen_size()
    win.move(max(0, (_w - 1180) // 2), max(0, (_h - 800) // 3))
    _apply_css(_main_css(cfg))
    win.connect("destroy", Gtk.main_quit)

    outer = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
    win.add(outer)

    hdr = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=14)
    hdr.get_style_context().add_class("hdr")
    hdr.set_margin_start(16); hdr.set_margin_end(16)
    hdr.set_margin_top(10); hdr.set_margin_bottom(10)
    t = Gtk.Label(label=f"SpeakType {__version__}"); t.get_style_context().add_class("title")
    hdr.pack_start(t, False, False, 0)
    h = Gtk.Label(label=T("v_hint")); h.get_style_context().add_class("hint")
    hdr.pack_start(h, False, False, 0)
    close = Gtk.Button(label=T("v_close"))
    close.connect("clicked", lambda *_: win.destroy())
    hdr.pack_end(close, False, False, 0)
    outer.pack_start(hdr, False, False, 0)

    nb = Gtk.Notebook()
    nb.set_tab_pos(Gtk.PositionType.TOP)
    outer.pack_start(nb, True, True, 0)
    nb.append_page(build_history_page(cfg, win, nb), Gtk.Label(label=T("v_tab")))
    nb.append_page(build_settings_page(cfg, win, nb), Gtk.Label(label=T("s_tab")))

    def on_key(_w, ev):
        if ev.keyval == Gdk.KEY_Escape:
            win.destroy()
            return True
        return False
    win.connect("key-press-event", on_key)
    win.show_all()
    nb.set_current_page(1 if tab == "settings" else 0)  # must come AFTER show_all
    _log(f"run_main tab={tab!r} pages={nb.get_n_pages()} current={nb.get_current_page()}")
    win.present_with_time(Gtk.get_current_event_time() or 0)
    Gtk.main()


# ----------------------------------------------------------------------------
# Hotkey installation (GNOME custom keybindings)
# ----------------------------------------------------------------------------
SCHEMA = "org.gnome.settings-daemon.plugins.media-keys"
KBASE = "/org/gnome/settings-daemon/plugins/media-keys/custom-keybindings/"
KB_SCHEMA = SCHEMA + ".custom-keybinding"   # must be addressed as SCHEMA:PATH


def _gset(path, key, value):
    return subprocess.run(["gsettings", "set", path, key, value],
                          capture_output=True, text=True)


def _gget(path, key):
    return subprocess.run(["gsettings", "get", path, key],
                          capture_output=True, text=True).stdout.strip()


def _wrapper(path_script, cmd, py, script):
    """Write a tiny shell wrapper so the hotkey always uses the right python."""
    os.makedirs(os.path.dirname(path_script), exist_ok=True)
    with open(path_script, "w") as f:
        f.write(f'#!/bin/sh\nexport DISPLAY="${{DISPLAY:-:0}}"\n'
                f'PY="{py}"\n[ -x "$PY" ] || PY=python3\n'
                f'exec "$PY" "{script}" {cmd} "$@"\n')
    os.chmod(path_script, 0o755)
    return path_script


def install(cfg, quiet=False):
    """Install wrapper scripts and register GNOME custom keybindings."""
    bindir = _home(".local", "bin")
    script = os.path.abspath(__file__)
    py_gui = _python_with(["gi"])
    py_tk = _python_with(["tkinter"])
    jobs = {
        "record":   (_wrapper(os.path.join(bindir, "speaktype-f9.sh"), "record", py_tk, script),
                     cfg["hotkeys"]["record"], "speaktype-record"),
        "history":  (_wrapper(os.path.join(bindir, "speaktype-history.sh"), "history", py_gui, script),
                     cfg["hotkeys"]["history"], "speaktype-history"),
        "history_alt": (os.path.join(bindir, "speaktype-history.sh"),
                        cfg["hotkeys"].get("history_alt", ""), "speaktype-history-alt"),
        "settings": (_wrapper(os.path.join(bindir, "speaktype-settings.sh"), "settings", py_gui, script),
                     cfg["hotkeys"].get("settings", ""), "speaktype-settings"),
    }
    try:
        cur = _gget(SCHEMA, "custom-keybindings")
        listing = re.findall(r"'([^']+)'", cur)
    except Exception:
        listing = []
    for _k, (cmdpath, binding, name) in jobs.items():
        if not binding:
            continue
        path = f"{KBASE}{name}/"
        if path not in listing:
            listing.append(path)
        _gset(f"{KB_SCHEMA}:{path}", "name", f"'{name}'")
        _gset(f"{KB_SCHEMA}:{path}", "command", f"'{cmdpath}'")
        _gset(f"{KB_SCHEMA}:{path}", "binding", f"'{binding}'")

    # Retire legacy vocotype-* bindings: same keys bound twice means every press
    # toggles twice (start+stop, or stop+start -> the "it restart by itself" bug).
    retired = []
    mine = {v[1] for v in jobs.values() if v[1]}
    for path in list(listing):
        slug = path.rstrip("/").rsplit("/", 1)[-1]
        if not slug.startswith("vocotype-"):
            continue
        old = _gget(f"{KB_SCHEMA}:{path}", "binding").strip("'")
        if old and (old in mine or slug in ("vocotype-global-f9", "vocotype-history",
                                            "vocotype-history-alt")):
            _gset(f"{KB_SCHEMA}:{path}", "binding", "''")
            retired.append(f"{slug} ({old})")

    _gset(SCHEMA, "custom-keybindings", "[" + ", ".join(f"'{p}'" for p in listing) + "]")
    if retired and not quiet:
        print("retired legacy bindings:", ", ".join(retired))
    if not quiet:
        print("installed wrappers in", bindir)
        print("registered hotkeys:", {k: v[1] for k, v in jobs.items() if v[1]})


# ----------------------------------------------------------------------------
# record flow (the hotkey entry point)
# ----------------------------------------------------------------------------
def _notify(msg):
    try:
        subprocess.Popen(["notify-send", "-t", "1200", "SpeakType", msg],
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except Exception:
        pass


def _lock_toggle():
    """Serialize toggle invocations so a single key event can't race with itself."""
    import fcntl
    fh = open(LOCK_FILE, "a")
    fcntl.flock(fh, fcntl.LOCK_EX)
    return fh


def _read_ms(path):
    try:
        return int(open(path).read().strip())
    except Exception:
        return 0


def _kill_esc_grabber():
    try:
        pid = int(open(ESC_PID_FILE).read().strip())
        os.kill(pid, 15)
    except Exception:
        pass
    for p in (ESC_PID_FILE,):
        try:
            os.remove(p)
        except Exception:
            pass


def _busy_processing():
    """True while a previous dictation is still being transcribed/polished."""
    pid = _read_ms(BUSY_FILE)
    if pid and os.path.exists(f"/proc/{pid}"):
        try:
            with open(f"/proc/{pid}/cmdline", "rb") as f:
                if b"speaktype" in f.read():
                    return True
        except Exception:
            return True
    try:
        os.remove(BUSY_FILE)
    except Exception:
        pass
    return False


def _start_recording(cfg, now):
    if _busy_processing():
        _notify("上一段还在识别，请稍候…" if cfg["language"] == "zh"
                else "Still transcribing the last clip…")
        _log("start ignored: previous clip still processing")
        return 0
    open(START_FILE, "w").write(str(now))
    open(STATE_FILE, "w").close()
    for p in (WAV_FILE, PROG_FILE, STOP_FILE):
        try:
            os.remove(p)
        except Exception:
            pass
    try:
        with open(TARGET_FILE, "w") as f:
            f.write(win_id())
    except Exception:
        pass
    proc = subprocess.Popen(
        ["pw-record", "--channels", "1", "--rate", str(cfg["asr"]["sample_rate"]),
         "--format", "s16", WAV_FILE],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    open(PID_FILE, "w").write(str(proc.pid))
    _notify("🎤 录音中，按 F9 / Esc 结束" if cfg["language"] == "zh"
            else "🎤 Recording — F9 / Esc to stop")
    py_tk = _python_with(["tkinter"])
    subprocess.Popen([py_tk, os.path.abspath(__file__), "overlay"],
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                     start_new_session=True)
    # Esc-to-stop: passive X11 grab lives as long as the recording does
    esc = subprocess.Popen([sys.executable, os.path.abspath(__file__), "escwait"],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                           start_new_session=True)
    open(ESC_PID_FILE, "w").write(str(esc.pid))
    return 0


def _stop_recording(cfg, now):
    open(STOP_FILE, "w").write(str(now))  # cooldown marker — see record_toggle
    _kill_esc_grabber()
    if not os.path.exists(STATE_FILE):
        return 0
    os.remove(STATE_FILE)
    start = _read_ms(START_FILE)
    dur = now - start
    if os.path.exists(PID_FILE):
        try:
            os.kill(int(open(PID_FILE).read().strip()), 2)  # SIGINT -> pw-record flushes
        except Exception:
            pass
    if dur < 800:
        _notify("录音太短，已忽略" if cfg["language"] == "zh" else "Too short, ignored")
        for p in (WAV_FILE, PROG_FILE):
            try:
                os.remove(p)
            except Exception:
                pass
        return 0
    time.sleep(0.4)
    progress_write("asr")
    _notify("识别中…" if cfg["language"] == "zh" else "Transcribing…")
    open(BUSY_FILE, "w").write(str(os.getpid()))
    try:
        return _process(cfg)
    finally:
        try:
            os.remove(BUSY_FILE)
        except Exception:
            pass


def record_toggle(cfg):
    """F9-style toggle, serialized and guarded.

    Three guards against the classic "I pressed F9 to stop and it started again":
      1. flock — one toggle at a time, no same-press races;
      2. STOP_COOLDOWN — a start within N ms of a stop is a repeat, ignore it;
      3. BUSY — never start while the previous clip is still being transcribed.
    """
    now = int(time.time() * 1000)
    with _lock_toggle():
        if now - _read_ms(os.path.join(RUN_DIR, f"{APP}-rec.last")) < DEBOUNCE_MS:
            _log("toggle ignored: debounce")
            return 0
        open(os.path.join(RUN_DIR, f"{APP}-rec.last"), "w").write(str(now))
        if os.path.exists(STATE_FILE):
            return _stop_recording(cfg, now)
        if now - _read_ms(STOP_FILE) < STOP_COOLDOWN_MS:
            _log("start ignored: within post-stop cooldown")
            return 0
        return _start_recording(cfg, now)


def escwait(cfg):
    """Grab Esc system-wide while a recording is in progress (X11, no deps).

    Uses a passive X11 key grab on the root window, so Esc works even though the
    overlay never takes keyboard focus. Exits as soon as the recording state file
    disappears (stopped by F9 or by us); pressing Esc stops the recording.
    While recording, Esc is consumed by SpeakType (that is the point).
    """
    import ctypes
    import ctypes.util
    if os.environ.get("XDG_SESSION_TYPE") == "wayland":
        _log("escwait: wayland — passive key grabs unsupported, Esc unavailable")
        return 0
    if not os.environ.get("DISPLAY"):
        return 1
    try:
        x11 = ctypes.CDLL(ctypes.util.find_library("X11") or "libX11.so.6")
    except OSError:
        _log("escwait: libX11 not available")
        return 1
    x11.XOpenDisplay.restype = ctypes.c_void_p
    x11.XOpenDisplay.argtypes = [ctypes.c_char_p]
    dpy = x11.XOpenDisplay(None)
    if not dpy:
        return 1
    dpy_p = ctypes.c_void_p(dpy)
    x11.XDefaultRootWindow.restype = ctypes.c_ulong
    x11.XDefaultRootWindow.argtypes = [ctypes.c_void_p]
    root = x11.XDefaultRootWindow(dpy_p)
    x11.XKeysymToKeycode.restype = ctypes.c_ubyte
    x11.XKeysymToKeycode.argtypes = [ctypes.c_void_p, ctypes.c_ulong]
    esc_kc = int(x11.XKeysymToKeycode(dpy_p, 0xFF1B))  # XK_Escape
    # Swallow BadAccess if another client already grabbed Esc.
    x11.XSetErrorHandler(ctypes.CFUNCTYPE(ctypes.c_int, ctypes.c_void_p, ctypes.c_void_p)(lambda d, e: 0))
    AnyModifier, GrabModeAsync = 1 << 15, 1
    x11.XGrabKey.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_uint,
                             ctypes.c_ulong, ctypes.c_int, ctypes.c_int, ctypes.c_int]
    x11.XUngrabKey.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_uint, ctypes.c_ulong]
    x11.XGrabKey(dpy_p, esc_kc, AnyModifier, root, 1, GrabModeAsync, GrabModeAsync)
    x11.XSync(dpy_p, 0)
    x11.XPending.argtypes = [ctypes.c_void_p]
    x11.XNextEvent.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    ev = ctypes.create_string_buffer(192)  # sizeof(XEvent)
    _log("escwait: armed")
    try:
        while os.path.exists(STATE_FILE):
            if x11.XPending(dpy_p):
                x11.XNextEvent(dpy_p, ctypes.byref(ev))
                etype = ctypes.cast(ev, ctypes.POINTER(ctypes.c_int))[0] & 0x7F
                if etype == 2:  # KeyPress (masked against core events)
                    x11.XUngrabKey(dpy_p, esc_kc, AnyModifier, root)
                    x11.XFlush(dpy_p)
                    _log("escwait: Esc pressed -> stop")
                    subprocess.Popen([sys.executable, os.path.abspath(__file__), "stop"],
                                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                    return 0
            else:
                time.sleep(0.05)
    finally:
        x11.XUngrabKey(dpy_p, esc_kc, AnyModifier, root)
        x11.XCloseDisplay(dpy_p)
    return 0


def _process(cfg):
    try:
        raw = transcribe_file(cfg, WAV_FILE)
    except Exception as e:
        result_write("error", 0)
        print(f"transcribe failed: {type(e).__name__}: {e}", file=sys.stderr)
        return 1
    if not raw:
        result_write("empty")
        return 0
    if cfg.get("noise_guard", True) and is_noise(raw):
        print(f"[skip] {tr(cfg,'noise_skip')}: {raw}")
        result_write("noise")
        return 0
    print(f"[raw] {raw}")
    final = polish(cfg, raw, progress_cb=lambda d, t: progress_write("polish", d, t))
    print(f"[final] {final}")
    if not final:
        result_write("empty")
        return 0
    if os.environ.get("SPEAKTYPE_DRY_RUN") == "1":
        print("[dry-run] not pasted")
    else:
        type_text(final, cfg)
        history_append(final)
        print("[typed]")
    result_write("ok", len(final))
    return 0


# ----------------------------------------------------------------------------
# CLI
# ----------------------------------------------------------------------------
def cmd_test(cfg, seconds):
    """Record N seconds then transcribe (no paste) — health check."""
    print(f"recording {seconds}s… speak now")
    p = subprocess.Popen(["pw-record", "--channels", "1", "--rate",
                          str(cfg["asr"]["sample_rate"]), "--format", "s16", WAV_FILE])
    time.sleep(seconds)
    p.send_signal(2)
    time.sleep(0.5)
    try:
        raw = transcribe_file(cfg, WAV_FILE)
    except Exception as e:
        print(f"FAIL: {type(e).__name__}: {e}")
        return 1
    print("raw:", raw)
    if raw and cfg["llm"].get("enabled"):
        print("polished:", polish(cfg, raw))
    return 0


def main(argv=None):
    ap = argparse.ArgumentParser(prog=APP, description="Global voice input (VoCoType engine)")
    sub = ap.add_subparsers(dest="cmd")
    sub.add_parser("record", help="toggle recording (hotkey entry)")
    sub.add_parser("stop", help="stop the current recording (idempotent)")
    sub.add_parser("escwait", help="internal: grab Esc while recording")
    sub.add_parser("overlay", help="recording overlay window")
    sub.add_parser("history", help="history viewer")
    sub.add_parser("settings", help="settings window")
    p_inst = sub.add_parser("install", help="install wrappers + hotkeys")
    p_inst.add_argument("--quiet", action="store_true")
    p_test = sub.add_parser("test", help="record N seconds and transcribe")
    p_test.add_argument("-s", "--seconds", type=int, default=4)
    sub.add_parser("version")
    args = ap.parse_args(argv)

    cfg = load_config()
    if args.cmd in (None, "version"):
        print(f"{APP} {__version__}")
        return 0
    if args.cmd == "record":
        return record_toggle(cfg)
    if args.cmd == "stop":
        with _lock_toggle():
            return _stop_recording(cfg, int(time.time() * 1000))
    if args.cmd == "escwait":
        return escwait(cfg)
    if args.cmd == "overlay":
        return run_overlay(cfg) or 0
    if args.cmd in ("history", "settings"):
        return run_main(cfg, "settings" if args.cmd == "settings" else "history") or 0
    if args.cmd == "install":
        install(cfg, quiet=getattr(args, "quiet", False))
        return 0
    if args.cmd == "test":
        return cmd_test(cfg, args.seconds)
    ap.print_help()
    return 1


if __name__ == "__main__":
    sys.exit(main())


