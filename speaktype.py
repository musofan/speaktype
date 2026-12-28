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

import ctypes
import difflib

import argparse
import array
import base64
import json
import math
import os
import re
import shutil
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
CORR_FILE = os.path.join(CONFIG_DIR, APP, "corrections.json")
AUDIO_DIR = os.path.join(HIST_DIR, "audio")
DELETED_FILE = os.path.join(HIST_DIR, "deleted.tsv")   # tombstones, so sync won't resurrect
SYNC_STATE = os.path.join(HIST_DIR, "sync.json")
LAST_FILE = os.path.join(HIST_DIR, "last.txt")
CRED_FILE = os.path.join(CONFIG_DIR, APP, "github.json")  # 0600, token lives here

RUN_DIR = "/tmp"
STATE_FILE = os.path.join(RUN_DIR, f"{APP}-rec.state")
WAV_FILE = os.path.join(RUN_DIR, f"{APP}-rec.wav")
# The recorder writes here first.  Only a fully-flushed, header-valid WAV is
# atomically published to WAV_FILE.  A half-written WAV carries a placeholder
# data size (0xFFFFFFFF ≈ 2.1e9 frames); a consumer doing `'h' * nframes` on it
# tries to allocate ~19 GB and gets OOM-killed — which cascades into a systemd
# scope kill that takes down the Hermes gateway living in the same scope.
WAV_TMP_FILE = os.path.join(RUN_DIR, f"{APP}-rec.wav.recording")
PID_FILE = os.path.join(RUN_DIR, f"{APP}-rec.pid")
START_FILE = os.path.join(RUN_DIR, f"{APP}-rec.start")
PROG_FILE = os.path.join(RUN_DIR, f"{APP}-rec.progress")
TARGET_FILE = os.path.join(RUN_DIR, f"{APP}-rec.target")
WATCH_PID_FILE = os.path.join(RUN_DIR, f"{APP}-watch.pid")
PASTED_FILE = os.path.join(RUN_DIR, f"{APP}-pasted.txt")
AUTOSTART_DIR = os.environ.get("XDG_CONFIG_HOME", _home(".config")) + "/autostart"
AUTOSTART_FILE = os.path.join(AUTOSTART_DIR, f"{APP}-altwatch.desktop")
STOP_FILE = os.path.join(RUN_DIR, f"{APP}-rec.stopped")   # cooldown after a stop
BUSY_FILE = os.path.join(RUN_DIR, f"{APP}-rec.busy")     # transcription in progress
ESC_PID_FILE = os.path.join(RUN_DIR, f"{APP}-rec.esc.pid")
LOCK_FILE = os.path.join(RUN_DIR, f"{APP}-rec.lock")
CALLS_LOG = os.path.join(RUN_DIR, f"{APP}-calls.log")
MAIN_LOG = os.path.join(RUN_DIR, f"{APP}.log")
RECORDER_LOG = os.path.join(RUN_DIR, f"{APP}-recorder.log")  # pw-record/arecord stderr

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
        "polish_level": "standard",        # light | standard | deep
        "gist": True,                      # append a "-- 要点" summary block
        "single_shot_chars": 900,         # below this the whole text goes in one call
        "chunk_chars": 450,
        "timeout": 30,                      # per-attempt; over this we switch models
        "retry": 1,                        # one retry, then the fallback model
        "fallback_model": "deepseek-flash",     # fast model if the primary stalls
        "hedge_ms": 8000,                    # race the fallback after this many ms
        "polish_deadline_ms": 9000,         # wait this long for polish before pasting
        "workers": 6,
    },
    "asr": {
        "socket": "/run/user/1000/vocotype-fcitx5.sock",
        "sample_rate": 16000,
        "device": "",                        # "" = PipeWire default; e.g. "plughw:0,0" pins an ALSA card
    },
    "gemini": {                              # Google AI Studio — speech-to-text
        "enabled": False,                    # set True + api_key to use Gemini ASR
        "api_key": "",                       # prefer env GEMINI_API_KEY
        "model": "gemini-helium",            # any Gemini model with Audio modality
        "proxy": "",                         # "" = auto-detect Clash; e.g. "http://127.0.0.1:7897"
        "timeout": 30,
    },
    "history": {
        "keep_audio": True,                # keep the original wav next to each entry
        "max_audio": 300,                  # how many clips to retain
    },
    "learn": {
        "enabled": True,                   # learn your manual fixes from the clipboard
        "watch_secs": 600,                 # how long to watch after each paste
    },
    "paste": {
        "keep_clipboard": True,            # do NOT restore old clipboard after paste
        "activate_target": True,           # re-focus the window that had focus at record start
    },
    "noise_guard": True,
    "sync": {                              # GitHub gist as the cloud store
        "enabled": False,
        "auto": True,
        "proxy": "",                       # e.g. http://127.0.0.1:7897 when GitHub is blocked
        "gist_id": "",
    },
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
    "rec_title":     {"zh": "录音中 · {key} 结束 / Esc 取消", "en": "Recording · {key} to finish, Esc to cancel"},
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
    "st_silent":     {"zh": "没检测到声音，未粘贴", "en": "No audio detected — nothing pasted"},
    "st_silent_sub": {"zh": "麦克风没有输入信号，请检查连接/静音/输入源", "en": "No signal from the mic — check connection / mute / input source"},
    "st_empty":      {"zh": "未识别到语音", "en": "No speech recognized"},
    "st_empty_sub":  {"zh": "这次没有粘贴，请再说一次", "en": "Nothing pasted — try again"},
    "st_error":      {"zh": "识别失败", "en": "Recognition failed"},
    "st_error_sub":  {"zh": "文字没生成，按 F9 重试；详情见 /tmp/speaktype-record.log",
                      "en": "Nothing generated — press F9 again; see /tmp/speaktype-record.log"},
    "st_cancel":     {"zh": "已取消", "en": "Cancelled"},
    "st_cancel_sub": {"zh": "这段录音已丢弃，不会识别", "en": "Clip discarded — nothing was transcribed"},
    # viewer
    "v_title":       {"zh": "语音识别历史", "en": "Voice input history"},
    "v_hint":        {"zh": "双击或回车复制    Delete 删除    Esc 关闭", "en": "Double-click/Enter copy   Delete removes   Esc closes"},
    "v_close":       {"zh": "关闭", "en": "Close"},
    "v_delete":      {"zh": "删除选中", "en": "Delete selected"},
    "v_copied":      {"zh": "已复制 {n} 字（{ts}），现在可以 Ctrl+V 粘贴", "en": "Copied {n} chars ({ts}) — Ctrl+V to paste"},
    "v_deleted":     {"zh": "已删除一条（{ts}），还剩 {n} 条", "en": "Deleted one ({ts}), {n} left"},
    "v_empty":       {"zh": "（暂无历史记录）", "en": "(no history yet)"},
    "v_copy":        {"zh": "复制", "en": "Copy"},
    "v_polish":      {"zh": "润色", "en": "Polish"},
    "v_polishing":   {"zh": "润色中…", "en": "Polishing…"},
    "v_polished":    {"zh": "已润色（{n} 字）", "en": "Polished ({n} chars)"},
    "v_polish_fail": {"zh": "润色失败：{msg}", "en": "Polish failed: {msg}"},
    "v_copied_short": {"zh": "已复制 {n} 字", "en": "Copied {n} chars"},
    "v_audio":       {"zh": "原录音", "en": "Audio"},
    "v_audio_tip":   {"zh": "下载这次的原录音（WAV）", "en": "Download the original recording (WAV)"},
    "v_audio_saved": {"zh": "原录音已保存到 {path}", "en": "Saved to {path}"},
    "v_audio_missing": {"zh": "这条没有原录音（开启保留后才会有）", "en": "No audio stored for this entry"},
    "v_audio_fail":  {"zh": "保存失败：{msg}", "en": "Save failed: {msg}"},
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
    "s_llm_on":      {"zh": "已启用", "en": "On"},
    "s_llm_level":   {"zh": "润色强度", "en": "Polish level"},
    "s_lvl_light":   {"zh": "轻度 — 只删口头禅、补标点，一字不改", "en": "Light — fillers & punctuation only, nothing reworded"},
    "s_lvl_standard":{"zh": "标准 — 纠错 + 整理结构 + 要点总结（Gemini 风格）", "en": "Standard — fix misreads, organise, key points (Gemini style)"},
    "s_lvl_deep":    {"zh": "深度 — 再按话题分段重组（长内容）", "en": "Deep — + topic paragraphs for long text"},
    "s_llm_level_hint": {"zh": "不臆造事实；失败会自动退回本地清洗稿", "en": "Never invents facts; falls back to the cleaned transcript"},
    "s_llm_gist":    {"zh": "附加要点", "en": "Append key points"},
    "s_llm_gist_hint": {"zh": "长内容（400 字以上）末尾加 3-5 条要点", "en": "Add 3-5 bullets at the end for long dictation"},
    "s_llm_off":     {"zh": "已停用", "en": "Off"},
    "s_key_set":     {"zh": "已配置（留空保持不变）", "en": "Configured (blank = keep)"},
    "s_hk_capture":  {"zh": "录制", "en": "Record"},
    "s_hk_capturing": {"zh": "请按下组合键…（Esc 取消）", "en": "Press the combo… (Esc cancels)"},
    "s_hk_weak":     {"zh": "提示：没有修饰键的按键可能被系统忽略", "en": "Note: a key without modifiers may be ignored"},
    # sync
    "s_sync":        {"zh": "账号与同步（GitHub）", "en": "Account & sync (GitHub)"},
    "s_sync_off":    {"zh": "未登录", "en": "Not signed in"},
    "s_sync_on":     {"zh": "已登录：@{login}", "en": "Signed in: @{login}"},
    "s_sync_gh":     {"zh": "用本机 gh 登录", "en": "Use local gh login"},
    "s_sync_login":  {"zh": "登录", "en": "Sign in"},
    "s_sync_logout": {"zh": "退出登录", "en": "Sign out"},
    "s_sync_now":    {"zh": "立即同步", "en": "Sync now"},
    "s_sync_enable": {"zh": "启用云同步", "en": "Cloud sync"},
    "s_sync_auto":   {"zh": "每次听写后自动同步", "en": "Auto-sync after each dictation"},
    "s_sync_token":  {"zh": "GitHub Token（只需 gist 权限）", "en": "GitHub token (gist scope)"},
    "s_sync_note":   {"zh": "历史只存在你自己的私有 Gist，不经过任何第三方服务器；Token 存在本机 0600 文件，不会写进仓库",
                      "en": "History lives in your own private gist — no third-party server. The token stays in a 0600 file on this machine."},
    "s_sync_signup": {"zh": "还没有 GitHub 账号？去注册", "en": "No GitHub account? Sign up"},
    "s_sync_none":   {"zh": "未配置（登录后自动创建私有 Gist）", "en": "Not configured (a private gist is created on sign-in)"},
    "s_save":        {"zh": "保存", "en": "Save"},
    "s_cancel":      {"zh": "取消", "en": "Cancel"},
    "s_saved":       {"zh": "已保存。快捷键需点「应用快捷键」生效。", "en": "Saved. Click 'Apply hotkeys' to register shortcuts."},
    "s_asr":         {"zh": "语音引擎（VoCoType socket）", "en": "ASR engine (VoCoType socket)"},
    "s_mic":         {"zh": "麦克风输入设备", "en": "Mic input device"},
    "s_keep_audio":  {"zh": "保留原录音", "en": "Keep original audio"},
    "s_keep_audio_hint": {"zh": "在历史里点音频图标即可下载；最多保留 300 条",
                          "en": "Click the audio icon in history to download; keeps the last 300"},
    "s_vocab":       {"zh": "用词纠正（自动学习）", "en": "Word corrections (auto-learned)"},
    "s_vocab_hint":  {"zh": "改完文字后全选复制一下，我就会记住 错词 → 对词",
                      "en": "Edit the pasted text, select-all and copy: I learn wrong -> right"},
    "s_vocab_toggle": {"zh": "启用/停用", "en": "Enable/Disable"},
    "s_vocab_del":   {"zh": "删除选中", "en": "Delete selected"},
    "s_vocab_clear": {"zh": "清空全部", "en": "Clear all"},
    "s_vocab_empty": {"zh": "（还没有学到任何纠正）", "en": "(nothing learned yet)"},
    "s_vocab_deleted": {"zh": "已删除", "en": "Deleted"},
    "s_vocab_cleared": {"zh": "词汇表已清空", "en": "Vocabulary cleared"},
    "s_mic_default": {"zh": "跟随系统默认（PipeWire）", "en": "System default (PipeWire)"},
    "s_mic_hint":    {"zh": "某个麦没声音时在这里固定到一张声卡", "en": "Pin a specific card when the default source is silent"},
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


def list_capture_devices():
    """ALSA capture devices as [(label, plughw id)] for the settings combo."""
    out = []
    try:
        r = subprocess.run(["arecord", "-l"], capture_output=True, text=True, timeout=5)
        for m in re.finditer(r"card (\d+): (.+?) \[(.+?)\], device (\d+): (.+?) \[(.+?)\]",
                             r.stdout):
            card, _cs, cname, dev, _ds, dname = m.groups()
            out.append((f"card {card} {cname} · {dname}", f"plughw:{card},{dev}"))
    except Exception as e:
        _log(f"list_capture_devices failed: {e}")
    return out


def _recorder_cmd(cfg):
    """pw-record on the PipeWire default, or arecord on a pinned ALSA device.

    Always record to WAV_TMP_FILE, never WAV_FILE: an in-progress recording has
    a placeholder WAV header that must not be exposed at the stable path that
    other tools (and the agent) read.  See _publish_wav().
    """
    rate = str(cfg["asr"]["sample_rate"])
    dev = (cfg["asr"].get("device") or "").strip()
    if dev.startswith(("plughw:", "hw:")):
        # Explicit ALSA card (rare: only when PipeWire is not taking over ALSA).
        return ["arecord", "-D", dev, "-f", "S16_LE", "-r", rate, "-c", "1", WAV_TMP_FILE]
    if dev:
        # A PipeWire source node name/serial — pin the capture to that mic.
        return ["pw-record", "--target", dev, "--channels", "1", "--rate", rate,
                "--format", "s16", WAV_TMP_FILE]
    return ["pw-record", "--channels", "1", "--rate", rate, "--format", "s16", WAV_TMP_FILE]


def _wav_frame_count_safe(path):
    """Return (ok, frames, rate) parsed from the raw WAV header.

    Validates the 'data' chunk size against the real file size on disk.  An
    un-finalized recording has a placeholder data size of 0xFFFFFFFF, which
    would otherwise decode to ~2.1e9 frames.  Refusing that value is what stops
    downstream `'h' * nframes` analysis from allocating ~19 GB and triggering
    an OOM kill.
    """
    import struct as _struct
    try:
        fsize = os.path.getsize(path)
        if fsize < 44:
            return False, 0, 0
        with open(path, "rb") as fh:
            head = fh.read(12)
            if len(head) < 12 or head[0:4] != b"RIFF" or head[8:12] != b"WAVE":
                return False, 0, 0
            frames = ch = width = rate = 0
            pos = 12
            while pos + 8 <= fsize:
                fh.seek(pos)
                cid = fh.read(4)
                csz_b = fh.read(4)
                if len(csz_b) < 4:
                    break
                csz = _struct.unpack("<I", csz_b)[0]
                data_off = pos + 8
                if cid == b"fmt " and csz >= 16:
                    fmt = fh.read(min(csz, 40))
                    ch = _struct.unpack("<H", fmt[2:4])[0]
                    rate = _struct.unpack("<I", fmt[4:8])[0]
                    # fmt layout: audioFmt(2) channels(2) rate(4) byteRate(4)
                    #             blockAlign(2) bitsPerSample(2)
                    # blockAlign == bytes per sample frame == wave.sampwidth.
                    width = _struct.unpack("<H", fmt[12:14])[0] or (
                        _struct.unpack("<H", fmt[14:16])[0] // 8)
                elif cid == b"data":
                    if csz == 0xFFFFFFFF or csz > fsize - data_off:
                        return False, 0, 0          # placeholder / half-written
                    frames = csz // max(1, ch * width)
                    break
                pos = data_off + csz + (csz & 1)     # RIFF chunks are word-aligned
            if not frames or not ch or not width or not rate:
                return False, 0, 0
            return True, frames, rate
    except Exception:
        return False, 0, 0


def _wait_pid_gone(pid, timeout=5.0):
    """Block until a recorder process has actually exited (header finalized)."""
    if not pid:
        return
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except OSError:
            return
        time.sleep(0.05)


def _publish_wav(timeout=3.0):
    """Validate WAV_TMP_FILE then atomically publish it as WAV_FILE.

    Returns the frame count on success, 0 on failure.  os.replace() is atomic,
    so a reader at the stable path sees either the old complete file or the new
    complete file — never a half-written header.
    """
    ok, frames, _rate = False, 0, 0
    deadline = time.monotonic() + timeout
    while True:
        ok, frames, _rate = _wav_frame_count_safe(WAV_TMP_FILE)
        if ok or time.monotonic() >= deadline:
            break
        time.sleep(0.05)
    if not ok:
        _log("publish: WAV header invalid/unfinalized, refusing to publish")
        return 0
    try:
        os.replace(WAV_TMP_FILE, WAV_FILE)
    except OSError as e:
        _log(f"publish: os.replace failed: {e}")
        return 0
    _log(f"publish: ok ({frames} frames)")
    return frames


def _agc_wav(src, dst, target_peak=8000):
    """Prepare a 16-bit mono WAV for ASR.

    1) High-pass to remove DC drift/rumble.
    2) Trim leading/trailing silence (VAD) so late/early speech isn't drowned
       by long silent stretches — a top cause of '啦啦啦'/'啊' hallucinations.
    3) Rescale so peaks sit at a healthy level (never clipped).
    Returns dst on success, src on failure.
    """
    try:
        with wave.open(src, "rb") as w:
            rate, ch, sw, n = w.getframerate(), w.getnchannels(), w.getsampwidth(), w.getnframes()
            raw = w.readframes(n)
        if sw != 2 or ch != 1 or not raw:
            return src
        data = array.array("h")
        data.frombytes(raw)
        N = len(data)
        if N < rate // 2:  # <0.5s, nothing to do
            return src

        # --- 1) DC removal (one-pole high-pass, ~80 Hz @ 16k) ---
        alpha = 0.96
        px = py = 0
        hp = array.array("h", [0]) * N
        peak = 0
        for i, x in enumerate(data):
            y = alpha * (py + x - px)
            px, py = x, y
            yc = int(max(-32767, min(32767, y)))
            hp[i] = yc
            a = -yc if yc < 0 else yc
            if a > peak:
                peak = a
        if peak == 0:
            return src

        # --- 2) VAD: frame RMS, find speech span ---
        frame = max(1, int(rate * 0.02))  # 20 ms
        rms = []
        for i in range(0, N, frame):
            seg = hp[i:i + frame]
            if not seg:
                break
            rms.append(math.sqrt(sum(v * v for v in seg) / len(seg)))
        if not rms:
            return src
        rms_sorted = sorted(rms)
        # noise floor = 20th percentile; threshold = max(floor*3, 12% of peak rms)
        floor = rms_sorted[int(len(rms_sorted) * 0.2)]
        thr = max(floor * 3.0, rms_sorted[-1] * 0.12)
        voiced = [i for i, v in enumerate(rms) if v >= thr]
        changed = False
        if voiced:
            lo, hi = voiced[0], voiced[-1] + 1
            # keep 0.15s padding on both sides
            pad = max(1, int(0.15 / 0.02))
            lo = max(0, lo - pad)
            hi = min(len(rms), hi + pad)
            s0, s1 = lo * frame, min(N, hi * frame)
            if s1 - s0 >= rate // 4 and (s0 > 0 or s1 < N):  # trim >=0.25s total
                hp = hp[s0:s1]
                changed = True
                peak = max((abs(v) for v in hp), default=0) or peak

        # --- 3) level normalization ---
        clipped_orig = sum(1 for v in data if abs(v) >= 32000) * 100.0 / N > 0.05
        if not changed and not clipped_orig and 2500 <= peak <= 16000:
            return src  # already healthy, no need to touch
        if peak:
            scale = target_peak / peak
            # Quiet mics (e.g. a USB mic with low hardware gain) peak around
            # 500-1500.  Capping at 3x left them at ~2000, far below the level
            # Paraformer expects, causing repeated/garbled output.  Allow up to
            # 12x, but never amplify true near-silence (guarded by _reject_silence
            # upstream, and by the absolute peak floor here).
            max_gain = 12.0 if peak >= SILENCE_PEAK else 3.0
            if scale > max_gain:
                scale = max_gain
            for i in range(len(hp)):
                v = int(hp[i] * scale)
                hp[i] = max(-32767, min(32767, v))
        with wave.open(dst, "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(rate)
            w.writeframes(hp.tobytes())
        return dst
    except Exception as e:
        try:
            _log(f"agc: {e}")
        except Exception:
            pass
        return src


class SilentAudio(Exception):
    """Raised when a recording has no real audio — must never reach ASR.

    Feeding a dead-mic / silent WAV to Paraformer reliably produces hallucinated
    filler ('啦啦啦', '啊啊啊', 'hello hello').  Silence is an input condition,
    not speech, so we reject it here and tell the user instead of pasting junk.
    """
    def __init__(self, detail=""):
        self.detail = detail
        super().__init__(detail)


def _wav_levels(wav):
    """Return (peak, rms, voiced_ratio) for a 16-bit mono WAV.

    voiced_ratio = fraction of 20 ms frames whose peak exceeds VOICE_ABS.
    Used to tell genuine speech apart from a dead mic / empty source before
    the clip is handed to the recognizer.
    """
    try:
        with wave.open(wav, "rb") as w:
            rate, ch, sw, n = (w.getframerate(), w.getnchannels(),
                               w.getsampwidth(), w.getnframes())
            raw = w.readframes(n)
        if sw != 2 or ch != 1 or not raw:
            return None
        data = array.array("h")
        data.frombytes(raw)
        if not len(data):
            return 0.0, 0.0, 0.0
        peak = max(abs(min(data)), abs(max(data)))
        rms = math.sqrt(sum(v * v for v in data) / len(data))
        frame = max(1, int(rate * 0.02))
        voiced = total = 0
        for i in range(0, len(data), frame):
            seg = data[i:i + frame]
            if not seg:
                continue
            total += 1
            if max(abs(min(seg)), abs(max(seg))) >= VOICE_ABS:
                voiced += 1
        return float(peak), float(rms), (voiced / total if total else 0.0)
    except Exception as e:
        _log(f"levels: {type(e).__name__}: {e}")
        return None


# A live voice at normal mic distance easily clears these.  A silent/dead
# source sits at peak==0; even a very softly spoken word clears ~500 peak.
SILENCE_PEAK = 400       # peak below this  -> no usable signal at all
SILENCE_VOICED = 0.01    # <1% voiced frames -> effectively silence
VOICE_ABS = 200          # per-frame peak counted as "voiced"


def _reject_silence(wav):
    """Guard the ASR boundary: raise SilentAudio if the clip has no voice."""
    lvl = _wav_levels(wav)
    if lvl is None:
        # Could not inspect the file — let ASR try rather than block a possibly
        # valid clip; the hallucination guard downstream still applies.
        return
    peak, rms, voiced = lvl
    if peak < SILENCE_PEAK or voiced < SILENCE_VOICED:
        raise SilentAudio(f"peak={int(peak)} rms={int(rms)} voiced={voiced:.3%}")


def mic_health(wav):
    """Classify a clip so the user gets an actionable message.

    Returns (kind, detail) where kind is one of:
      'ok'       — signal clears the speech thresholds (nothing to fix)
      'dead'     — no signal at all (peak ~0): the source is muted / unplugged
      'weak'     — some signal but below the peak threshold: quiet mic,
                   wrong gain, or a mic far from the mouth
      'noise'    — clears the peak bar but almost no voiced frames: floor
                   noise, not speech (the AB13X USB-mic failure mode)
    `detail` carries the measured numbers for the log/notification.
    """
    try:
        lvl = _wav_levels(wav)
    except Exception:
        return "unknown", ""
    if lvl is None:
        return "unknown", ""
    peak, rms, voiced = lvl
    detail = f"peak={int(peak)} rms={int(rms)} voiced={voiced:.3%}"
    if peak < 60:
        return "dead", detail
    # A flat, non-zero signal (rms ≈ peak) is DC drift, not sound: the input is
    # open/unplugged and the ADC is sitting on an offset. Speech has rms well
    # below its peak (crest factor), so this only fires on dead inputs. Checked
    # before 'ok' so a loud-but-flat (clipped/DC) signal is never taken as voice.
    if peak and rms / peak > 0.85:
        return "dead", detail
    if peak >= SILENCE_PEAK and voiced >= SILENCE_VOICED:
        return "ok", detail
    if peak < SILENCE_PEAK:
        return "weak", detail
    return "noise", detail


def _proxy_opener(proxy=""):
    """Build a urllib opener that respects a proxy string; auto-detect Clash."""
    import urllib.request
    if not proxy:
        # Clash Verge Rev default mixed port
        proxy = "http://127.0.0.1:7897"
    return urllib.request.build_opener(
        urllib.request.ProxyHandler({"http": proxy, "https": proxy}))


def _gemini_key(cfg):
    return (os.environ.get("GEMINI_API_KEY")
            or (cfg.get("gemini") or {}).get("api_key", ""))


def _gemini_transcribe(cfg, wav):
    """Send the wav to Google AI Studio for speech-to-text.

    Uses the generateContent REST endpoint with the audio inlined as base64.
    Falls back to the local FunASR socket when Gemini is disabled, has no key,
    or errors out (network down, rate-limited, bad key).
    """
    import urllib.request, urllib.error
    gm = cfg.get("gemini") or {}
    if not gm.get("enabled"):
        return None  # not configured → local fallback
    key = _gemini_key(cfg)
    if not key:
        _log("gemini: no api key, falling back to local ASR")
        return None

    with open(wav, "rb") as f:
        audio_b64 = base64.b64encode(f.read()).decode()
    if len(audio_b64) > 20 * 1024 * 1024:
        _log("gemini: wav too large for inline audio, falling back to local ASR")
        return None

    model = gm.get("model", "gemini-helium")
    url = (f"https://generativelanguage.googleapis.com/v1beta/models/"
           f"{model}:generateContent?key={key}")
    prompt = ("Transcribe the following audio recording to plain text. "
              "Preserve the speaker's words faithfully. "
              "If there is no speech, output [NO_SPEECH]. "
              "Do not add commentary, timestamps, or speaker labels unless asked.")
    payload = json.dumps({
        "contents": [{
            "parts": [
                {"text": prompt},
                {"inline_data": {"mime_type": "audio/wav", "data": audio_b64}},
            ]
        }],
        "generationConfig": {"temperature": 0, "maxOutputTokens": 8192},
    }).encode()

    opener = _proxy_opener(gm.get("proxy", ""))
    req = urllib.request.Request(
        url, data=payload,
        headers={"Content-Type": "application/json"})
    timeout = int(gm.get("timeout", 30))
    t0 = time.time()
    try:
        with opener.open(req, timeout=timeout) as r:
            resp = json.loads(r.read())
        text = ""
        for cand in resp.get("candidates", []):
            for part in cand.get("content", {}).get("parts", []):
                if part.get("text"):
                    text += part["text"]
        text = text.strip()
        if not text or text == "[NO_SPEECH]":
            _log(f"gemini: empty/no-speech ({time.time()-t0:.1f}s)")
            return ""  # valid empty result
        _log(f"gemini: {len(text)} chars in {time.time()-t0:.1f}s")
        return text
    except urllib.error.HTTPError as e:
        body = e.read().decode(errors="replace")[:200]
        _log(f"gemini: HTTP {e.code} ({time.time()-t0:.1f}s) — {body}")
        return None  # fall back to local
    except Exception as e:
        _log(f"gemini: {type(e).__name__}: {e} ({time.time()-t0:.1f}s)")
        return None  # fall back to local


def transcribe_file(cfg, wav):
    """Send the finished wav to the engine, return raw text.

    Primary: Gemini speech-to-text (if configured). Fallback: local FunASR.
    """
    # REJECT SILENCE FIRST.  This is the root fix: a dead mic or empty PipeWire
    # source produces an all-zero WAV that passes the header check; without
    # this guard it reaches Paraformer and comes back as '啦啦啦'/'啊啊啊'.
    _reject_silence(wav)
    # Normalize level before ASR: clipped or near-silent audio triggers hallucinations.
    agc_path = wav + ".agc.wav"
    feed = _agc_wav(wav, agc_path)

    # Try Gemini first
    gemini_text = _gemini_transcribe(cfg, feed)
    if gemini_text is not None:
        return gemini_text

    # Local fallback
    r = _sock_call(cfg, {"type": "transcribe", "audio_path": feed,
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
    """Reject ASR hallucinations that carry no real information.

    Two families:
      1. silence/music babble with no CJK and few unique chars ('the the the');
      2. single-syllable CJK loops produced by Paraformer on a dead mic:
         '啦啦啦', '啊啊啊', '啦啦啦啦啦', '嗯嗯嗯', even '啊啊，啦啦啦哦'.
    The old version returned False for ANY CJK text, so every one of those
    hallucinations was pasted straight into the user's document.
    """
    if not text:
        return True
    # strip punctuation/space to inspect the informational core
    core = "".join(ch for ch in text
                   if not ch.isspace() and ch not in "，。！？,.!?、；：~…—-")
    if not core:
        return True

    # (2) CJK hallucination: very few distinct chars, heavily repeated.
    cjk = [ch for ch in core if re.match(r"[一-鿿]", ch)]
    if cjk:
        uniq = set(cjk)
        # Repeated single-syllable FILLER chars.  A dead mic makes Paraformer
        # loop on 啊/啦/嗯/哦/额.  Use an explicit filler set so real short
        # answers like 谢谢/好的/是是 are not mistaken for noise.
        FILLER = set("啦啊嗯哦额呃呣嘛呀吧")
        if uniq and uniq <= FILLER and len(cjk) >= 2:
            return True
        short_vocab = set(ch for ch in core if not ch.isspace())
        if short_vocab and short_vocab <= FILLER and len(core) >= 4:
            return True
        return False

    # (1) no CJK: few unique chars => noise ('the the the', 'hello hello')
    uniq = set(ch for ch in core)
    return len(uniq) < 5


# ----------------------------------------------------------------------------
# LLM polish (BYOK, OpenAI-compatible, chunked parallel)
# ----------------------------------------------------------------------------
# ----------------------------------------------------------------------------
# Speech cleanup — deterministic, works even with the LLM switched off
# ----------------------------------------------------------------------------
FILLER_CHARS = "嗯呃额唔哦噢"
# words that are fillers only when a comma follows (那个/这个 can be real)
FILLER_WORDS = ("就是说", "你知道吧", "你知道", "对吧", "对不对", "怎么说呢",
                "反正吧", "我是说", "那个啥", "然后呢", "这样子吧", "对吧对吧")
# stutter whitelist: 看看/谢谢/刚刚/慢慢 are real words and must survive
REPEATABLE = ("我们", "你们", "这个", "那个", "就是", "然后", "所以", "但是",
              "因为", "我", "你", "他", "她", "那", "这", "嗯", "呃", "啊", "额", "哦")


def speech_clean(text):
    """Strip verbal tics, stutter and duplicated clauses — nothing else.

    This runs on every dictation, with or without an LLM, so even a bare
    install produces readable text. It never rewrites wording.
    """
    if not text:
        return text
    t = text

    # 1) stutter: only on a whitelist, because 看看/谢谢/刚刚 are real words
    for w in sorted(REPEATABLE, key=len, reverse=True):
        t = re.sub(rf"(?:{re.escape(w)}){{2,}}", w, t)

    # 2) filler phrases at a clause boundary
    for w in FILLER_WORDS:
        t = re.sub(rf"(?<=[，。、；：！？\s])(?:{re.escape(w)})[，,、]?\s*", "", t)
        t = re.sub(rf"^(?:{re.escape(w)})[，,、]?\s*", "", t)

    # 3) 那个/这个 are fillers only when they are set off by a comma
    t = re.sub(r"(?<=[，。、；：！？\s])(?:那个|这个)[，,、]\s*", "", t)
    t = re.sub(r"^(?:那个|这个)[，,、]\s*", "", t)

    # 4) hesitation inside a clause: 嗯/呃/唔 are never real words, so they can
    #    go anywhere (啊/哦/噢/额 stay boundary-only — 金额/额度 are words)
    t = re.sub(r"(?<=[\u4e00-\u9fa5])[嗯呃唔]+(?=[\u4e00-\u9fa5，。！？、])", "", t)
    t = re.sub(rf"(?<=[，。、；：！？\s])[{FILLER_CHARS}][，,、]?\s*", "", t)
    t = re.sub(rf"^[{FILLER_CHARS}][，,、]?\s*", "", t)

    # 5) punctuation hygiene
    t = re.sub(r"[，,]{2,}", "，", t)
    t = re.sub(r"[。．]{2,}", "。", t)
    t = re.sub(r"([，。；：！？])\1+", r"\1", t)
    t = re.sub(r"(?<=[\u4e00-\u9fa5])\s+(?=[\u4e00-\u9fa5])", "", t)
    t = t.strip(" ，,、；;")

    # 6) a clause that merely repeats the one before it
    parts = re.split(r"(?<=[。！？；\n])", t)
    out = []
    for part in parts:
        if not part.strip():
            continue
        if out and len(part) >= 4:
            a = re.sub(r"[^\u4e00-\u9fa5A-Za-z0-9]", "", out[-1])
            b = re.sub(r"[^\u4e00-\u9fa5A-Za-z0-9]", "", part)
            if a and b and difflib.SequenceMatcher(None, a, b).ratio() >= 0.8:
                continue
        out.append(part)
    t = "".join(out)
    if t and t[-1] not in "。！？…":
        t += "。"
    return t


# ----------------------------------------------------------------------------
# LLM polish — faithful editor, BYOK, OpenAI-compatible
# ----------------------------------------------------------------------------
POLISH_LEVELS = ("light", "standard", "deep")

POLISH_SYSTEM = {
    "zh": {
        "head": (
            "你收到一段语音识别的原始文字。识别可能有同音字、专有名词、数字错误，"
            "口语里也有重复和省略。请把它整理成可以直接发给别人、或者当成需求/提示词使用的文本。\n\n"
            "要求：\n"
            "1. 纠正明显的识别错误：同音字、专业名词、人名、产品名、数字，可以按上下文推断正确写法。\n"
            "2. 删掉口头禅、重复和结巴，补全口语里省略的主语和连接词；"
            "不要改变说话人的意思，不要丢掉具体信息。\n"
            "3. 按逻辑整理结构：分段；原文在逐条列举时用列表。\n"
            "4. 不要臆造原文没有的事实、数字或结论。\n"
            "5. 不要写「以下是整理」「希望对你有帮助」这类废话，直接输出正文。"
        ),
        "light": (
            "只做最小改动：删口头禅与重复、补标点。"
            "不要调整语序，不要分段，不要改写句子，不要纠正用词。"
        ),
        "deep": (
            "内容较长且跨多个话题时，按话题分段，每段第一句优先直接使用说话人的原句；"
            "只有原话本身在逐条列举时才用列表。"
        ),
        "gist": (
            "最后另起一段，以「—— 要点」开头，用 3 到 5 条短句总结这段内容的核心结论与待办。"
            "每条必须来自原文。"
        ),
    },
    "en": {
        "head": (
            "You receive a raw speech-to-text transcript. It may contain homophone "
            "errors, wrong names or numbers, plus filler and elisions. Turn it into "
            "text that can be sent to someone or used as a prompt.\n\n"
            "Rules:\n"
            "1. Fix obvious transcription errors: homophones, proper nouns, names, "
            "numbers — infer the right spelling from context.\n"
            "2. Remove filler, repetition and stutter; restore elided subjects and "
            "connectives. Keep the speaker's meaning and every concrete detail.\n"
            "3. Organise: paragraphs, and bullets when the speaker was enumerating.\n"
            "4. Do not invent facts, numbers or conclusions.\n"
            "5. No chatter such as 'Here is the cleaned text' — output the body only."
        ),
        "light": (
            "Minimal edits only: fillers, repetition and punctuation. Do not reorder, "
            "do not split paragraphs, do not reword."
        ),
        "deep": (
            "For long text covering several topics, split into paragraphs by topic, "
            "starting each with the speaker's own sentence."
        ),
        "gist": (
            "After the body, add a paragraph starting with '-- Key points' with 3 to 5 "
            "short bullets summarising conclusions and to-dos, all from the text."
        ),
    },
}

# output that means the model answered instead of editing
ASSISTANT_ARTIFACTS = ("以下是", "下面是", "总结如下", "希望对你有帮助", "需要我", "我可以帮你",
                       "如果你需要", "总结：", "here is", "here's the", "sure,", "below is",
                       "i've cleaned", "i have cleaned")


def polish_system_prompt(cfg, text_len=0, with_gist=False):
    """Build the editor prompt for the configured strength.

    light     — minimal faithful edit, nothing reworded
    standard  — fix recognition errors, organise, optional key points
    deep      — as standard plus topic paragraphing for long text
    """
    lang = "en" if cfg.get("language") == "en" else "zh"
    spec = POLISH_SYSTEM[lang]
    lvl = (cfg["llm"].get("polish_level") or "standard")
    if lvl not in POLISH_LEVELS:
        lvl = "standard"
    if lvl == "light":
        parts = [POLISH_SYSTEM[lang]["head"].split("\n\n")[0],
                 "\n\n" + spec["light"]]
    else:
        parts = [spec["head"]]
        if lvl == "deep":
            parts.append("\n\n" + spec["deep"])
    if with_gist and lvl != "light":
        parts.append("\n\n" + spec["gist"])
    return "".join(parts)


GIST_PROMPT = {
    "zh": ("读下面这段语音听写整理稿，用 3 到 5 条短句概括其中的关键结论、决定和待办。"
           "每条一行、以「- 」开头；只能使用原文已有的信息，不得推测或补充；"
           "只输出这几条要点，不要任何前后缀。"),
    "en": ("Read the transcript below and summarise it in 3 to 5 short bullets, one "
           "per line starting with '- '. Use only what the text says; do not infer "
           "or add anything. Output the bullets only."),
}


def polish_gist(cfg, body):
    """A separate, tiny request so long (chunked) text gets one clean block."""
    import urllib.request
    lang = "en" if cfg.get("language") == "en" else "zh"
    # The gist is a tiny, latency-sensitive request; the primary may be a
    # thinking model that stalls on shared gateways, so prefer the fast
    # fallback when one is configured.
    model = (cfg["llm"].get("fallback_model") or "").strip() or cfg["llm"].get("model", "")
    payload = {
        "model": model,
        "messages": [{"role": "system", "content": GIST_PROMPT[lang]},
                     {"role": "user", "content": body[:2000]}],
        "temperature": 0,
        "max_tokens": cfg["llm"].get("max_tokens", 8192),
        "stream": False,
    }
    req = urllib.request.Request(
        _chat_url(cfg), data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json",
                 "Authorization": "Bearer " + _llm_key(cfg)})
    r = json.loads(urllib.request.urlopen(req, timeout=cfg["llm"].get("timeout", 120)).read())
    out = (r["choices"][0]["message"].get("content") or "").strip()
    lines = [l.strip() for l in out.splitlines() if l.strip().startswith(("-", "•", "*"))]
    if not lines:
        return ""
    if len(lines) > 6:
        lines = lines[:6]
    head = "-- Key points" if lang == "en" else "—— 要点"
    return head + "\n" + "\n".join(l.rstrip() for l in lines)


def tidy_spacing(text):
    """Remove the stray spaces models like to put between Chinese characters.

    Spaces around Latin words are kept ("用 Gemini 来做"); only CJK-to-CJK and
    punctuation-to-CJK gaps collapse.
    """
    if not text:
        return text
    t = text
    t = re.sub(r"(?<=[\u4e00-\u9fa5])\s+(?=[\u4e00-\u9fa5])", "", t)
    t = re.sub(r"(?<=[，。、；：！？])\s+(?=[\u4e00-\u9fa5“「（])", "", t)
    t = re.sub(r"(?<=[\u4e00-\u9fa5])\s+(?=[，。、；：！？])", "", t)
    t = re.sub(r"[ \t]{2,}", " ", t)
    return t.strip()


def polish_guard(orig, out, level=None):
    """Reject a polish that invented, dropped or reframed the content.

    Returns the accepted text, or None to fall back to the cleaned original.
    Levels differ: `light` keeps the strict "nothing may change" bounds, while
    `standard`/`deep` are allowed to organise and summarise (the Gemini-style
    output the user asked for), just not to invent facts or talk back.
    """
    if not out:
        return None
    o = " ".join(orig.split())
    t = " ".join(out.split())
    if not t:
        return None
    low = t.lower()
    for bad in ASSISTANT_ARTIFACTS:
        if bad in low:
            _log(f"polish: rejected, assistant artifact {bad!r}")
            return None
    strict = (level or "standard") == "light"
    min_ratio, max_ratio, max_novel = (0.55, 1.6, 0.25) if strict else (0.40, 3.2, 0.50)
    if len(o) >= 30 and len(t) < min_ratio * len(o):
        _log(f"polish: rejected, over-summarised ({len(o)} -> {len(t)} chars)")
        return None
    if len(t) > max_ratio * len(o) + max(10, int(0.1 * len(o))):
        _log(f"polish: rejected, grew too much ({len(o)} -> {len(t)} chars)")
        return None
    if len(o) >= 30:
        known = set(o) | set("，。、；：！？（）「」“”‘’…—-·《》  \n\t0123456789")
        novel = sum(1 for ch in t if ch not in known)
        if novel / max(1, len(t)) > max_novel:
            _log(f"polish: rejected, {novel}/{len(t)} chars never spoken")
            return None
    return t


def _llm_key(cfg):
    return os.environ.get("SPEAKTYPE_API_KEY") or cfg["llm"].get("api_key", "")


def _chat_url(cfg):
    base = cfg["llm"]["base_url"].rstrip("/")
    # tolerate a full endpoint already pasted (ends with /chat/completions)
    if base.endswith("/chat/completions"):
        return base
    return base + "/chat/completions"


def _polish_request(cfg, text, max_tokens=None, with_gist=False, model=None):
    """One chat request. Raises PolishTruncated when the model spent its whole
    budget thinking and returned nothing usable (Gemini-style thinking models)."""
    import urllib.request
    if model is None:
        model = cfg["llm"]["model"]
    sys_prompt = polish_system_prompt(cfg, len(text), with_gist=with_gist)
    pairs = [p for p in corrections_load()
             if p.get("status", "active") == "active" and len(p["wrong"]) >= 2]
    if pairs:
        pairs = sorted(pairs, key=lambda p: -p.get("count", 1))[:20]
        vocab = "；".join(f"{p['wrong']}→{p['right']}" for p in pairs)
        sys_prompt += ("\n用户纠正过的词表（请按这些写法输出）：" + vocab if cfg.get("language") == "zh"
                       else "\nUser-corrected vocabulary (spell them exactly this way): " + vocab)
    payload = {
        "model": model,
        "messages": [
            {"role": "system", "content": sys_prompt},
            {"role": "user", "content": text},
        ],
        "temperature": cfg["llm"].get("temperature", 0),
        "max_tokens": int(max_tokens or cfg["llm"].get("max_tokens", 8192)),
        "stream": False,
    }
    req = urllib.request.Request(
        _chat_url(cfg), data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json",
                 "Authorization": "Bearer " + _llm_key(cfg)})
    r = json.loads(urllib.request.urlopen(req, timeout=cfg["llm"].get("timeout", 60)).read())
    ch = r["choices"][0]
    msg = ch["message"]
    body = (msg.get("content") or "").strip()
    if not body:
        reason = ch.get("finish_reason")
        thought = len(msg.get("reasoning_content") or "")
        raise PolishTruncated(f"empty body (finish={reason}, reasoning={thought})")
    return body


class PolishTruncated(RuntimeError):
    """The model produced no text (usually all tokens went to thinking)."""


def _gemini_polish(cfg, text, with_gist=False):
    """Polish text via Google AI Studio (same key + proxy as transcription).

    Returns the polished text, or None when Gemini is not configured or errors.
    """
    import urllib.request, urllib.error
    gm = cfg.get("gemini") or {}
    if not gm.get("enabled"):
        return None
    key = _gemini_key(cfg)
    if not key:
        return None

    model = gm.get("model", "gemini-helium")
    url = (f"https://generativelanguage.googleapis.com/v1beta/models/"
           f"{model}:generateContent?key={key}")
    sys_prompt = polish_system_prompt(cfg, len(text), with_gist=with_gist)
    pairs = [p for p in corrections_load()
             if p.get("status", "active") == "active" and len(p["wrong"]) >= 2]
    if pairs:
        pairs = sorted(pairs, key=lambda p: -p.get("count", 1))[:20]
        vocab = "；".join(f"{p['wrong']}→{p['right']}" for p in pairs)
        sys_prompt += ("\n用户纠正过的词表（请按这些写法输出）：" + vocab
                       if cfg.get("language") == "zh"
                       else "\nUser-corrected vocabulary (spell them exactly this way): " + vocab)

    payload = json.dumps({
        "contents": [{
            "parts": [
                {"text": sys_prompt + "\n\n" + text},
            ]
        }],
        "generationConfig": {
            "temperature": 0,
            "maxOutputTokens": int(cfg["llm"].get("max_tokens", 8192)),
        },
    }).encode()

    opener = _proxy_opener(gm.get("proxy", ""))
    req = urllib.request.Request(
        url, data=payload,
        headers={"Content-Type": "application/json"})
    timeout = int(gm.get("timeout", 30))
    t0 = time.time()
    try:
        with opener.open(req, timeout=timeout) as r:
            resp = json.loads(r.read())
        out = ""
        for cand in resp.get("candidates", []):
            for part in cand.get("content", {}).get("parts", []):
                if part.get("text"):
                    out += part["text"]
        out = out.strip()
        if not out:
            _log(f"gemini-polish: empty ({time.time()-t0:.1f}s)")
            return None
        _log(f"gemini-polish: {len(out)} chars in {time.time()-t0:.1f}s")
        return out
    except Exception as e:
        _log(f"gemini-polish: {type(e).__name__}: {e} ({time.time()-t0:.1f}s)")
        return None


def llm_polish_one(cfg, text, tries=None, with_gist=False):
    """Polish one chunk, retrying flaky gateways before giving up.

    If the configured model is unresponsive (a common failure of Gemini-style
    thinking models on shared gateways), fall back to the fastest capable model
    so the user never waits a minute for text that a 3-second model produces.
    """
    fb = (cfg["llm"].get("fallback_model") or "").strip()
    hedge = bool(fb) and fb != cfg["llm"].get("model") and \
        int(cfg["llm"].get("hedge_ms", 0)) > 0
    if hedge:
        return _polish_hedged(cfg, text, fb, with_gist)
    tries = int(tries or cfg["llm"].get("retry", 1))
    last = None
    for attempt in range(max(1, tries)):
        try:
            return _polish_request(cfg, text, with_gist=with_gist)
        except PolishTruncated as e:
            last = e
            bigger = int(int(cfg["llm"].get("max_tokens", 8192)) * (attempt + 2))
            if attempt + 1 < tries:
                _log(f"polish: {e}; retrying with max_tokens={bigger}")
                try:
                    return _polish_request(cfg, text, max_tokens=bigger,
                                           with_gist=with_gist)
                except Exception as e2:
                    last = e2
        except Exception as e:
            last = e
            if attempt + 1 < tries:
                _log(f"polish: {type(e).__name__}: {e}; retry {attempt + 1}")
                time.sleep(1.5 * (attempt + 1))
    if fb and fb != cfg["llm"].get("model"):
        _log(f"polish: {cfg['llm'].get('model')} failed ({last}); using fallback {fb}")
        return _polish_request(cfg, text, with_gist=with_gist, model=fb,
                               max_tokens=int(cfg["llm"].get("max_tokens", 8192)))
    raise last if last else RuntimeError("polish failed")


def _polish_once(cfg, text, model, with_gist):
    """One request on a given model, doubling the budget once if it truncated."""
    mt = int(cfg["llm"].get("max_tokens", 8192))
    try:
        return _polish_request(cfg, text, with_gist=with_gist, model=model)
    except PolishTruncated:
        return _polish_request(cfg, text, max_tokens=mt * 2, with_gist=with_gist,
                               model=model)


def _polish_hedged(cfg, text, fallback_model, with_gist):
    """Race the primary model against the fast fallback after a grace period.

    The primary gets `hedge_ms` alone. If it has not answered by then, the
    fallback is fired in parallel and the first usable answer wins — a stall on
    the primary costs the grace period, not the whole timeout. A primary that
    fails fast (error, not silence) hands over to the fallback immediately, and
    a fallback that fails (e.g. HTTP 429) does not abandon a still-running
    primary — we keep waiting for whichever one succeeds until the deadline.
    """
    from concurrent.futures import ThreadPoolExecutor, wait, FIRST_COMPLETED
    grace = int(cfg["llm"].get("hedge_ms", 8000)) / 1000.0
    deadline = time.time() + float(cfg["llm"].get("timeout", 30)) + grace
    ex = ThreadPoolExecutor(max_workers=2)
    started_fb = False
    last = None

    def fire_fallback(pending, why):
        nonlocal started_fb
        if not started_fb:
            _log(f"polish: {why}, racing {fallback_model}")
            pending.add(ex.submit(_polish_once, cfg, text, fallback_model, with_gist))
            started_fb = True

    try:
        primary = cfg["llm"]["model"]
        pending = {ex.submit(_polish_once, cfg, text, primary, with_gist)}
        t_grace = time.time() + grace
        while pending and time.time() < deadline:
            now = time.time()
            if not started_fb and now < t_grace:
                wait_for = t_grace - now
            else:
                fire_fallback(pending, f"{primary} silent for {grace:.0f}s")
                wait_for = deadline - now
            done, pending = wait(pending, timeout=max(0.05, wait_for),
                                 return_when=FIRST_COMPLETED)
            for f in done:
                try:
                    return f.result()
                except Exception as e:
                    last = e
                    fire_fallback(pending, f"{primary} failed ({type(e).__name__}: {e})")
        raise last if last else RuntimeError("polish timed out")
    finally:
        ex.shutdown(wait=False)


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
    """Clean the speech, then let the LLM edit it — and verify it stayed faithful.

    Order matters:
      1. speech_clean() always runs (fillers, stutter, duplicated clauses), so a
         bare install still produces readable text;
      2. short/medium dictations go to the model in ONE request — splitting them
         into 250-char pieces destroyed cross-sentence structure;
      3. anything the model returns must pass polish_guard(), otherwise the
         cleaned text is used verbatim. A dictation tool must never paste a
         summary of what the user said.
    """
    cleaned = speech_clean(text)
    llm = cfg["llm"]
    if not (llm.get("enabled") and llm.get("base_url") and llm.get("model") and _llm_key(cfg)):
        return cleaned
    if not cleaned:
        return cleaned

    lvl = (llm.get("polish_level") or "standard")
    want_gist = bool(llm.get("gist")) and lvl != "light" and \
        len(cleaned) >= int(llm.get("gist_min_chars", 100))

    single = int(llm.get("single_shot_chars", 900))
    if len(cleaned) <= single:
        out = None
        # Gemini direct: same key + proxy as ASR
        gm_out = _gemini_polish(cfg, cleaned, with_gist=want_gist)
        if gm_out:
            out = gm_out
        else:
            try:
                out = llm_polish_one(cfg, cleaned, with_gist=want_gist)
            except PolishTruncated as e:
                # the model burned its budget on thinking — halving the text helps
                _log(f"polish: single-shot truncated ({e}), splitting")
                halves = split_chunks(cleaned, max(120, len(cleaned) // 2))
                if len(halves) > 1:
                    try:
                        parts = [llm_polish_one(cfg, h, with_gist=want_gist) for h in halves]
                        out = "".join(parts)
                    except Exception as e2:
                        _log(f"polish: split retry failed ({type(e2).__name__}: {e2})")
            except Exception as e:
                # a timeout means the gateway is sick: retrying halves doubles the
                # wait and still returns nothing. Keep the cleaned text instead.
                _log(f"polish: single-shot failed ({type(e).__name__}: {e}), keeping cleaned text")
        if progress_cb:
            progress_cb(1, 1)
        if not out:
            return cleaned
        body = tidy_spacing(polish_guard(cleaned, out, lvl) or cleaned)
        # single-shot already carries its key points
        return body if want_gist else body + _maybe_gist(cfg, body, cleaned)

    # long dictation: keep chunks coherent-sized, polish in parallel, guard each
    chunks = split_chunks(cleaned, int(llm.get("chunk_chars", 800)))
    results = [None] * len(chunks)
    done = [0]

    def work(i, ch):
        try:
            results[i] = polish_guard(ch, llm_polish_one(cfg, ch), lvl) or ch
        except Exception as e:
            _log(f"polish chunk {i} failed: {e}")
            results[i] = ch
        done[0] += 1
        if progress_cb:
            progress_cb(done[0], len(chunks))

    with ThreadPoolExecutor(max_workers=min(int(llm.get("workers", 6)), len(chunks))) as ex:
        for i, ch in enumerate(chunks):
            ex.submit(work, i, ch)
        ex.shutdown(wait=True)
    joined = "".join(r or "" for r in results).strip()
    body = tidy_spacing(polish_guard(cleaned, joined, lvl) or cleaned)
    return body + _maybe_gist(cfg, body, cleaned)


def _maybe_gist(cfg, body, cleaned):
    """Append key points once (chunked path, where the prompt can't ask for them)."""
    llm = cfg["llm"]
    if not llm.get("gist"):
        return ""
    if (llm.get("polish_level") or "standard") == "light":
        return ""
    if len(cleaned) < int(llm.get("gist_min_chars", 100)):
        return ""
    try:
        block = polish_gist(cfg, body)
    except Exception as e:
        _log(f"gist failed: {type(e).__name__}: {e}")
        return ""
    return ("\n\n" + block) if block else ""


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


# ----------------------------------------------------------------------------
# Personal vocabulary: learn the words the ASR keeps getting wrong
# ----------------------------------------------------------------------------

def corrections_load():
    """All learned (wrong -> right) pairs, most used first."""
    try:
        with open(CORR_FILE, encoding="utf-8") as f:
            data = json.load(f)
        pairs = data.get("pairs", []) if isinstance(data, dict) else data
        return [p for p in pairs if p.get("wrong") and p.get("right")]
    except Exception:
        return []


def corrections_save(pairs):
    try:
        os.makedirs(os.path.dirname(CORR_FILE), exist_ok=True)
        with open(CORR_FILE, "w", encoding="utf-8") as f:
            json.dump({"version": 1, "pairs": pairs}, f, ensure_ascii=False, indent=2)
        os.chmod(CORR_FILE, 0o600)
    except Exception as e:
        _log(f"corrections_save failed: {e}")


SENSITIVE_RE = re.compile(
    r"(?i)\b(password|passwd|passcode|token|secret|api[-_ ]?key|cvv|pin)\b"
    r"|密码|口令|验证码|短信验证"
    r"|gh[pousr]_[A-Za-z0-9]{10,}|sk-[A-Za-z0-9]{12,}"
    r"|\b\d{12,19}\b|\b\d{3}-\d{2}-\d{4}\b")


def looks_sensitive(text):
    """Never learn from things that smell like credentials or card numbers."""
    return bool(SENSITIVE_RE.search(text or ""))


def correction_add(wrong, right, status="candidate"):
    """Store one pair; a repeat sighting promotes a candidate to active."""
    pairs = corrections_load()
    for p in pairs:
        if p["wrong"] == wrong:
            p["right"] = right
            p["count"] = int(p.get("count", 1)) + 1
            p["last"] = time.strftime("%Y-%m-%d %H:%M:%S")
            if p["count"] >= 2 and p.get("status") == "candidate":
                p["status"] = "active"
            if status == "active":
                p["status"] = "active"
            break
    else:
        pairs.append({"wrong": wrong, "right": right, "count": 1, "status": status,
                      "hits": 0, "last": time.strftime("%Y-%m-%d %H:%M:%S")})
    corrections_save(pairs)
    return pairs


def correction_set_status(wrong, status):
    pairs = corrections_load()
    for p in pairs:
        if p["wrong"] == wrong:
            p["status"] = status
    corrections_save(pairs)


def correction_remove(wrong):
    corrections_save([p for p in corrections_load() if p["wrong"] != wrong])


def apply_corrections(text):
    """Longest-first replacement so overlapping wrongs don't fight."""
    if not text:
        return text
    pairs = [p for p in corrections_load()
             if p.get("status", "active") == "active" and len(p["wrong"]) >= 2]
    pairs.sort(key=lambda p: -len(p["wrong"]))
    out = text
    used = []
    for p in pairs:
        if p["wrong"] in out:
            out = out.replace(p["wrong"], p["right"])
            used.append(p["wrong"])
    if used:                                  # count hits so the UI can show value
        allp = corrections_load()
        for p in allp:
            if p["wrong"] in used:
                p["hits"] = int(p.get("hits", 0)) + 1
        corrections_save(allp)
    return out


def learn_from_correction(orig, edited):
    """Diff the pasted text against the user's fixed version -> word pairs.

    Guards (a copy of something unrelated must never teach us anything):
      * whole-string similarity >= 0.6 and length within 30%;
      * credentials / card numbers are refused outright;
      * a tiny high-confidence edit goes live at once, anything vaguer is only
        a candidate until it is seen a second time.
    """
    import difflib
    if not orig or not edited or orig == edited:
        return []
    if looks_sensitive(edited) or looks_sensitive(orig):
        _log("learn: refused, text looks sensitive")
        return []
    if not (0.7 <= len(edited) / max(1, len(orig)) <= 1.3):
        _log("learn: refused, lengths too different")
        return []
    sm = difflib.SequenceMatcher(None, orig, edited)
    ratio = sm.ratio()
    if ratio < 0.6:               # not the same sentence: ignore
        _log(f"learn: refused, similarity {ratio:.2f}")
        return []
    # Confidence comes from the size of the edit, not from string similarity:
    # a 2-char fix in a short sentence still has a low ratio but is a certain
    # correction. Scattered rewrites over many spots stay candidates.
    changed = sum(max(i2 - i1, j2 - j1) for tag, i1, i2, j1, j2 in sm.get_opcodes()
                  if tag == "replace")
    confident = changed <= max(2, int(0.2 * len(orig)))
    def cjk(ch):
        return bool(ch) and bool(re.match(r"[\u4e00-\u9fff]", ch))

    got = []
    for tag, i1, i2, j1, j2 in sm.get_opcodes():
        if tag != "replace":
            continue
        # A single-character swap is almost always one word misheard: widen the
        # window to the neighbouring ideographs so we learn 光明->光面, not 明->面
        # (a bare character swap would corrupt unrelated words later).
        if (i2 - i1) == 1 and (j2 - j1) == 1:
            while i1 > 0 and j1 > 0 and (i1 - 0) and cjk(orig[i1 - 1]) and cjk(edited[j1 - 1]) \
                    and (i2 - i1) < 3:
                i1 -= 1
                j1 -= 1
            while i2 < len(orig) and j2 < len(edited) and cjk(orig[i2]) and cjk(edited[j2]) \
                    and (i2 - i1) < 3:
                i2 += 1
                j2 += 1
        a = orig[i1:i2].strip()
        b = edited[j1:j2].strip()
        if not a or not b or a == b:
            continue
        if len(a) > 12 or len(b) > 16:      # whole-sentence rewrites: no
            continue
        # skip punctuation-only tweaks: identical after dropping non-word chars
        strip = lambda t: re.sub(r"[^\w\u4e00-\u9fff]", "", t)
        if strip(a) == strip(b):
            continue
        if not strip(a) or not strip(b):
            continue
        status = "active" if (confident and len(a) >= 2) else "candidate"
        correction_add(a, b, status=status)
        got.append((a, b, status))
    return got


def learnwatch(cfg):
    """Watch the clipboard after a paste; learn whatever the user fixed.

    Exits as soon as a newer paste happens (its own watcher takes over), when
    the user copies something unrelated, or after learn.watch_secs.
    """
    try:
        base = open(PASTED_FILE, encoding="utf-8").read()
    except Exception:
        return 0
    if not base.strip():
        return 0
    try:
        stamp = os.path.getmtime(PASTED_FILE)
    except Exception:
        return 0
    last = clip_read().decode("utf-8", "replace")
    end = time.time() + float(cfg.get("learn", {}).get("watch_secs", 600))
    _log(f"learnwatch: watching {len(base)} chars for edits")
    while time.time() < end:
        time.sleep(0.6)
        try:
            if os.path.getmtime(PASTED_FILE) != stamp:   # newer paste, stand down
                _log("learnwatch: superseded by a newer paste")
                return 0
        except Exception:
            return 0
        cur = clip_read().decode("utf-8", "replace")
        if not cur or cur == last or cur == base:
            continue
        last = cur
        pairs = learn_from_correction(base, cur)
        if pairs:
            _log(f"learnwatch: learned {pairs}")
            live = [(a, b) for a, b, st_ in pairs if st_ == "active"]
            pend = [(a, b) for a, b, st_ in pairs if st_ != "active"]
            parts = []
            if live:
                parts.append("已生效：" + "；".join(f"{a}→{b}" for a, b in live[:3]))
            if pend:
                parts.append("待确认：" + "；".join(f"{a}→{b}" for a, b in pend[:3]))
            msg = "  ".join(parts) or "已记下"
            _notify(("记住修改 " + msg) if cfg.get("language") == "zh"
                    else ("Learned " + msg))
            return 0
        _log(f"learnwatch: clipboard changed but too different ({len(cur)} chars)")
    return 0


def cmd_learn(cfg, quiet=False):
    """Explicit one-shot: clipboard is my corrected version of the last paste."""
    try:
        base = open(PASTED_FILE, encoding="utf-8").read()
    except Exception:
        if not quiet:
            print("没有可对照的上一条粘贴记录")
        return 1
    cur = clip_read().decode("utf-8", "replace")
    if not cur or cur == base:
        if not quiet:
            print("剪贴板里没有修改后的文本")
        return 1
    pairs = learn_from_correction(base, cur)
    if not quiet:
        print("学到：" + "；".join(f"{a}→{b}({st_})" for a, b, st_ in pairs) if pairs
              else "没找到词级差异")
    return 0 if pairs else 1


def type_text(text, cfg):
    """Put the text on the clipboard, focus the window the user was typing in,
    then send the paste key.

    Two things here matter more than they look:
      * focus comes from XGetInputFocus captured at recording start, not from
        _NET_ACTIVE_WINDOW (stale without a focus-tracking WM) and not from
        `xdotool windowactivate --sync` (times out on this session);
      * the paste key depends on WM_CLASS, because terminals want Ctrl+Shift+V
        — read via Xlib, since this xdotool build has no getwindowclassname.
    """
    xdo = _bin("xdotool")
    cur = _x_focus_window()
    rec_wid, rec_cls = _read_target()
    cls = rec_cls or _x_wm_class(_x_toplevel(cur or rec_wid))
    print(f"[paste] now={cur} recorded={rec_wid} class={cls!r} "
          f"name={win_name(rec_wid or cur)!r}")

    key = "ctrl+shift+v" if any(t in cls for t in TERMINALS) else "ctrl+v"
    if not clip_write(text.encode()):
        print("[paste] WARN clipboard write unverified")
    if rec_wid and rec_wid != cur and cfg["paste"].get("activate_target", True):
        if _x_restore_focus(rec_wid):
            print(f"[paste] focus restored to {rec_wid}")
        else:
            print(f"[paste] WARN could not focus {rec_wid}; pasting into {cur}")
    else:
        time.sleep(0.1)
    time.sleep(0.2)
    r = subprocess.run([xdo, "key", "--clearmodifiers", key], timeout=5,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=_env())
    time.sleep(0.35)
    back = clip_read()
    ok = back == text.encode()
    where = win_name(_x_focus_window())
    print(f"[paste] {'OK' if ok else 'CHECK'} {len(text)} chars via {key} "
          f"-> {where!r} (xdotool rc={r.returncode}, clipboard kept={'yes' if ok else 'no'})")
    return ok


# ----------------------------------------------------------------------------
# History
# ----------------------------------------------------------------------------
def history_append(text):
    """Append one entry and return its timestamp (also used for the audio file)."""
    ts = time.strftime("%Y-%m-%d %H:%M:%S")
    try:
        os.makedirs(HIST_DIR, exist_ok=True)
        with open(HIST_FILE, "a", encoding="utf-8") as f:
            f.write(f"{ts}\t{text}\n")
        with open(LAST_FILE, "w", encoding="utf-8") as f:
            f.write(text)
    except Exception as e:
        _log(f"history append failed: {e}")
    return ts


def audio_path(ts):
    """Where the original clip for a history entry lives."""
    return os.path.join(AUDIO_DIR, ts.replace(" ", "_").replace(":", "-") + ".wav")


def save_audio(ts, cfg):
    """Keep the raw recording alongside its history entry."""
    if not os.path.exists(WAV_FILE):
        return None
    try:
        os.makedirs(AUDIO_DIR, exist_ok=True)
        dst = audio_path(ts)
        shutil.copyfile(WAV_FILE, dst)
        keep = int((cfg.get("history") or {}).get("max_audio", 300))
        files = sorted((os.path.join(AUDIO_DIR, f) for f in os.listdir(AUDIO_DIR)),
                       key=os.path.getmtime, reverse=True)
        for f in files[keep:]:
            try:
                os.remove(f)
            except Exception:
                pass
        return dst
    except Exception as e:
        _log(f"save_audio failed: {e}")
        return None


def download_audio(ts):
    """Copy a stored clip into the user's Downloads folder; returns the path."""
    src = audio_path(ts)
    if not os.path.exists(src):
        return None
    dest_dir = ""
    try:
        dest_dir = subprocess.run(["xdg-user-dir", "DOWNLOAD"], capture_output=True,
                                  text=True, timeout=5).stdout.strip()
    except Exception:
        pass
    if not dest_dir or not os.path.isdir(dest_dir):
        dest_dir = _home("Downloads")
    os.makedirs(dest_dir, exist_ok=True)
    name = "speaktype-" + ts.replace(" ", "-").replace(":", "") + ".wav"
    dst = os.path.join(dest_dir, name)
    shutil.copyfile(src, dst)
    return dst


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
# GitHub sync — a private gist as the cloud store (no server, no account to run)
# ----------------------------------------------------------------------------
GIST_FILE = "speaktype-history.json"
GIST_DESC = "SpeakType voice history (private)"


def sync_cfg():
    cfg = load_config()
    s = cfg.get("sync") or {}
    return {
        "enabled": bool(s.get("enabled", False)),
        "auto": bool(s.get("auto", True)),
        "proxy": s.get("proxy", "") or "",
        "gist_id": s.get("gist_id", "") or "",
    }


def creds_load():
    """Token + login from ~/.config/speaktype/github.json (mode 0600)."""
    try:
        with open(CRED_FILE, encoding="utf-8") as f:
            d = json.load(f)
        return d if d.get("token") else {}
    except Exception:
        return {}


def creds_save(token, login="", gist_id=None):
    d = creds_load()
    d["token"] = token
    if login:
        d["login"] = login
    if gist_id is not None:
        d["gist_id"] = gist_id
    os.makedirs(os.path.dirname(CRED_FILE), exist_ok=True)
    fd = os.open(CRED_FILE, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(d, f)
    try:
        os.chmod(CRED_FILE, 0o600)
    except Exception:
        pass
    return d


def creds_clear():
    try:
        os.remove(CRED_FILE)
    except Exception:
        pass


def gh_token_from_cli():
    """Reuse an existing `gh auth login` instead of asking for a new token."""
    try:
        r = subprocess.run(["gh", "auth", "token"], capture_output=True, text=True, timeout=10)
        t = r.stdout.strip()
        return t if r.returncode == 0 and len(t) > 20 else ""
    except Exception:
        return ""


def _gh(method, path, token, payload=None, timeout=30, tries=3):
    """GitHub REST call with retries — mobile/CN links drop long reads often."""
    import urllib.request
    import urllib.error
    import http.client
    proxy = sync_cfg().get("proxy") if path.startswith("http") else ""
    url = path if path.startswith("http") else "https://api.github.com" + path
    data = json.dumps(payload).encode() if payload is not None else None
    opener = urllib.request.build_opener()
    if proxy:
        opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({"http": proxy, "https": proxy}))
    last = None
    for attempt in range(tries):
        req = urllib.request.Request(url, data=data, method=method)
        req.add_header("Authorization", "token " + token)
        req.add_header("Accept", "application/vnd.github+json")
        req.add_header("User-Agent", "speaktype/" + __version__)
        if data:
            req.add_header("Content-Type", "application/json")
        try:
            with opener.open(req, timeout=timeout) as r:
                return json.loads(r.read() or b"{}")
        except urllib.error.HTTPError as e:
            body = e.read().decode(errors="replace")[:200]
            if 500 <= e.code < 600 and attempt + 1 < tries:
                last = RuntimeError(f"HTTP {e.code}")
                time.sleep(1.5 * (attempt + 1))
                continue
            raise RuntimeError(f"HTTP {e.code}: {body}") from None
        except (urllib.error.URLError, http.client.HTTPException, TimeoutError, OSError) as e:
            last = e
            if attempt + 1 < tries:
                time.sleep(1.5 * (attempt + 1))
                continue
            raise RuntimeError(f"{type(e).__name__}: {e}") from None
    raise RuntimeError(f"{type(last).__name__}: {last}")


def history_deleted():
    out = set()
    try:
        for line in open(DELETED_FILE, encoding="utf-8"):
            ts = line.strip()
            if ts:
                out.add(ts)
    except Exception:
        pass
    return out


def history_tombstone(ts):
    try:
        os.makedirs(HIST_DIR, exist_ok=True)
        with open(DELETED_FILE, "a", encoding="utf-8") as f:
            f.write(ts + "\n")
    except Exception as e:
        _log(f"tombstone failed: {e}")


def sync_payload_local():
    return {
        "app": APP,
        "version": 1,
        "updated": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "entries": [[ts, text] for ts, text in history_entries(limit=100000)],
        "deleted": sorted(history_deleted()),
    }


def sync_merge(a, b):
    """Union of entries minus tombstones from either side. Append-only data +
    tombstones makes this conflict-free (same result regardless of order)."""
    deleted = set(a.get("deleted") or []) | set(b.get("deleted") or [])
    seen, merged = {}, []
    for payload in (a, b):
        for item in payload.get("entries") or []:
            try:
                ts, text = item[0], item[1]
            except Exception:
                continue
            if ts in deleted or not str(text).strip():
                continue
            seen[(ts, text)] = True
    for (ts, text) in seen:
        merged.append([ts, text])
    merged.sort(key=lambda e: (e[0], e[1]))
    return {"app": APP, "version": 1,
            "updated": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "entries": merged, "deleted": sorted(deleted)}


def gist_fetch(token, gist_id):
    try:
        g = _gh("GET", f"/gists/{gist_id}", token)
    except RuntimeError as e:
        if "404" in str(e):
            return None, ""
        raise
    files = g.get("files") or {}
    f = files.get(GIST_FILE) or (list(files.values())[0] if files else {})
    content = f.get("content") or ""
    if f.get("truncated") and f.get("raw_url"):
        import urllib.request
        with urllib.request.urlopen(f["raw_url"], timeout=30) as r:
            content = r.read().decode()
    try:
        return (json.loads(content) if content.strip() else {}), g.get("description", "")
    except Exception:
        return {}, g.get("description", "")


def gist_push(token, gist_id, payload):
    body = {"description": GIST_DESC,
            "files": {GIST_FILE: {"content": json.dumps(payload, ensure_ascii=False)}}}
    if gist_id:
        try:
            return _gh("PATCH", f"/gists/{gist_id}", token, body).get("id") or gist_id
        except RuntimeError as e:
            if "404" not in str(e):
                raise
    g = _gh("POST", "/gists", token, dict(body, public=False))
    return g.get("id", "")


def sync_now(cfg=None, quiet=False):
    """Pull the gist, merge, write local history, push back. Never loses data."""
    cred = creds_load()
    if not cred.get("token"):
        if not quiet:
            print("not logged in — run: speaktype.py login")
        return 1, "not logged in"
    token = cred["token"]
    st = sync_cfg()
    gid = cred.get("gist_id") or st["gist_id"]
    try:
        remote, _desc = gist_fetch(token, gid) if gid else ({}, "")
        local = sync_payload_local()
        before = len(local["entries"])
        merged = sync_merge(local, remote)
        # write merged history locally (this is also how a fresh machine fills up)
        history_rewrite([(ts, text) for ts, text in merged["entries"]])
        try:
            os.makedirs(HIST_DIR, exist_ok=True)
            with open(DELETED_FILE, "w", encoding="utf-8") as f:
                for ts in merged["deleted"]:
                    f.write(ts + "\n")
        except Exception:
            pass
        new_id = gist_push(token, gid, merged)
        if new_id and new_id != gid:
            creds_save(token, cred.get("login", ""), new_id)
            _save_sync_gist(new_id)
        added = len(merged["entries"]) - before
        msg = (f"已同步 {len(merged['entries'])} 条" + (f"（多出 {added} 条）" if added > 0 else ""))
        if not quiet:
            print(msg)
        _log(f"sync ok: {len(merged['entries'])} entries, +{added}")
        return 0, msg
    except Exception as e:
        _log(f"sync failed: {type(e).__name__}: {e}")
        if not quiet:
            print(f"sync failed: {type(e).__name__}: {e}")
        return 1, f"{type(e).__name__}: {e}"


def _save_sync_gist(gist_id):
    cfg = load_config()
    cfg.setdefault("sync", {})["gist_id"] = gist_id
    save_config(cfg)


def sync_auto_trigger():
    """Fire-and-forget push after a dictation; throttled, never blocks pasting."""
    st = sync_cfg()
    if not (st["enabled"] and st["auto"]) or not creds_load().get("token"):
        return
    stamp = os.path.join(RUN_DIR, f"{APP}-sync.last")
    try:
        now = time.time()
        if os.path.exists(stamp) and now - os.path.getmtime(stamp) < 15:
            return
        open(stamp, "w").write(str(int(now)))
    except Exception:
        pass
    try:
        subprocess.Popen([sys.executable, os.path.abspath(__file__), "sync", "--quiet"],
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         start_new_session=True)
    except Exception:
        pass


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
        # VU meter / timer follow the live temp file while recording; WAV_FILE
        # only holds the finalized previous take.
        live = WAV_TMP_FILE if os.path.exists(WAV_TMP_FILE) else WAV_FILE
        dur = os.path.getsize(live) / (cfg["asr"]["sample_rate"] * 2) if os.path.exists(live) else 0
        m, s = divmod(int(dur), 60)
        timer.config(text=f"{m:02d}:{s:02d}", fg=COL_RED)
        title.config(text=T("rec_title", key=key), fg=COL_FG)
        blink = (int(time.time() * 2) % 2) == 0
        dot.config(fg=COL_RED if blink else "#5a2020")
        lvl = mic_level(live)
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
            elif code == "silent":
                title.config(text=T("st_silent"), fg=COL_YEL)
                sub.config(text=T("st_silent_sub"))
            elif code == "empty":
                title.config(text=T("st_empty"), fg=COL_YEL)
                sub.config(text=T("st_empty_sub"))
            elif code == "cancel":
                title.config(text=T("st_cancel"), fg=COL_DIM)
                sub.config(text=T("st_cancel_sub"))
                cancelled[0] = True
            elif code.startswith("error"):
                msg = code.split(":", 1)[1] if ":" in code else ""
                title.config(text=T("st_error"), fg=COL_RED)
                sub.config(text=msg)
            else:
                title.config(text=T("st_ok", n=""), fg=COL_GRN)
            result.pack()
            return True
        return False

    stall = [0]
    cancelled = [False]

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
                    root.after(1200 if cancelled[0] else 3000, root.destroy)
                    return
                # Watchdog: if the worker died before writing a result, do not
                # sit on "transcribing" forever — say so and close.
                stall[0] += 1
                if stall[0] >= 600:      # ~120 s at 200 ms
                    title.config(text=T("st_error"), fg=COL_RED)
                    sub.config(text=T("st_error_sub"))
                    result.pack()
                    root.after(4000, root.destroy)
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


_CSS_PROV = None


def _apply_css(provider_css, reset=True):
    """Load (or re-load) the app stylesheet. Re-loading replaces the previous
    rules, so a font-size change restyles every open widget immediately."""
    Gtk, Gdk, _, _ = _gtk()
    global _CSS_PROV
    if _CSS_PROV is None:
        _CSS_PROV = Gtk.CssProvider()
        Gtk.StyleContext.add_provider_for_screen(
            Gdk.Screen.get_default(), _CSS_PROV, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)
    _CSS_PROV.load_from_data(provider_css.encode())
    if reset:
        try:
            Gtk.StyleContext.reset_widgets(Gdk.Screen.get_default())
        except Exception:
            pass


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
    button.audiobtn {{ padding: 0 5px; min-width: 0; min-height: 0;
                       border: none; background: transparent; opacity: 0.7; }}
    button.audiobtn:hover {{ opacity: 1; background: #eef3ff; border-radius: 4px; }}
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


_HIST_RELOAD = []


def reload_history_views():
    """Re-render every open history list (after a sync rewrote the file)."""
    for f in list(_HIST_RELOAD):
        try:
            f()
        except Exception as e:
            _log(f"history reload failed: {e}")


def _x_display():
    """Cached Xlib connection used to force input focus (see _x_focus)."""
    global _XDISP, _XLIB
    if _XLIB is None:
        import ctypes
        import ctypes.util
        name = ctypes.util.find_library("X11") or "libX11.so.6"
        lib = ctypes.CDLL(name)
        lib.XOpenDisplay.restype = ctypes.c_void_p
        lib.XOpenDisplay.argtypes = [ctypes.c_char_p]
        lib.XSetInputFocus.argtypes = [ctypes.c_void_p, ctypes.c_ulong,
                                       ctypes.c_int, ctypes.c_ulong]
        lib.XGetInputFocus.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_ulong),
                                       ctypes.POINTER(ctypes.c_int)]
        lib.XFlush.argtypes = [ctypes.c_void_p]
        _XLIB = lib
        _XDISP = lib.XOpenDisplay(None)
    return _XLIB, _XDISP


_XLIB = None
_XDISP = None


def _x_focus_window():
    """The X window that currently has keyboard focus (0 if unknown).

    This is what the user is really typing into; _NET_ACTIVE_WINDOW is stale
    on sessions where the WM does not track focus properly.
    """
    try:
        import ctypes
        lib, dpy = _x_display()
        w = ctypes.c_ulong(0)
        rev = ctypes.c_int(0)
        lib.XGetInputFocus(dpy, ctypes.byref(w), ctypes.byref(rev))
        return int(w.value)
    except Exception:
        return 0


def _x_toplevel(xid):
    """Walk parents up to the app window (immediate child of the root)."""
    try:
        import ctypes
        lib, dpy = _x_display()
        lib.XQueryTree.argtypes = [ctypes.c_void_p, ctypes.c_ulong,
                                   ctypes.POINTER(ctypes.c_ulong),
                                   ctypes.POINTER(ctypes.c_ulong),
                                   ctypes.POINTER(ctypes.POINTER(ctypes.c_ulong)),
                                   ctypes.POINTER(ctypes.c_uint)]
        lib.XFree.argtypes = [ctypes.c_void_p]
        cur = ctypes.c_ulong(xid)
        for _ in range(64):
            root = ctypes.c_ulong(0)
            parent = ctypes.c_ulong(0)
            kids = ctypes.POINTER(ctypes.c_ulong)()
            nkids = ctypes.c_uint(0)
            if not lib.XQueryTree(dpy, cur, ctypes.byref(root), ctypes.byref(parent),
                                  ctypes.byref(kids), ctypes.byref(nkids)):
                return xid
            if kids:
                lib.XFree(ctypes.cast(kids, ctypes.c_void_p))
            if parent.value == 0 or parent.value == root.value:
                return int(cur.value)
            cur = ctypes.c_ulong(parent.value)
        return xid
    except Exception:
        return xid


def _x_wm_class(xid):
    """WM_CLASS (lowercased res_class) of a window, read via Xlib.

    `xdotool getwindowclassname` does not exist in every build — this one
    lacks it — so the terminal check used to always see an empty string.
    """
    try:
        import ctypes
        lib, dpy = _x_display()

        class XClassHint(ctypes.Structure):
            _fields_ = [("res_name", ctypes.c_void_p), ("res_class", ctypes.c_void_p)]

        lib.XGetClassHint.argtypes = [ctypes.c_void_p, ctypes.c_ulong,
                                      ctypes.POINTER(XClassHint)]
        lib.XFree.argtypes = [ctypes.c_void_p]
        hint = XClassHint()
        if lib.XGetClassHint(dpy, ctypes.c_ulong(xid), ctypes.byref(hint)):
            cls = ""
            if hint.res_class:
                # must read the raw pointer: c_char_p would copy and XFree the copy
                cls = ctypes.string_at(hint.res_class).decode("utf-8", "replace").lower()
            for p in (hint.res_name, hint.res_class):
                if p:
                    lib.XFree(ctypes.c_void_p(p))
            return cls
    except Exception:
        pass
    return ""


def _x_restore_focus(xid, timeout=1.5):
    """Give keyboard focus back to a specific window; True when it took."""
    if not xid:
        return False
    try:
        import ctypes
        lib, dpy = _x_display()
        lib.XSetInputFocus(dpy, ctypes.c_ulong(int(xid)), 1, 0)  # RevertToPointerRoot
        lib.XFlush(dpy)
        end = time.time() + timeout
        while time.time() < end:
            if _x_focus_window() == int(xid):
                return True
            time.sleep(0.05)
    except Exception as e:
        _log(f"restore focus failed: {type(e).__name__}: {e}")
    return False


def _save_target():
    """Remember the focused window + its app class at recording start."""
    wid = _x_focus_window()
    cls = _x_wm_class(_x_toplevel(wid)) if wid else ""
    try:
        with open(TARGET_FILE, "w") as f:
            f.write(f"{wid}\t{cls}")
    except Exception:
        pass
    _log(f"target: wid={wid} class={cls!r}")
    return wid, cls


def _read_target():
    try:
        raw = open(TARGET_FILE).read().strip()
    except Exception:
        return 0, ""
    if "\t" in raw:
        w, c = raw.split("\t", 1)
    else:                       # legacy file: bare window id
        w, c = raw, ""
    try:
        return int(w.strip()), c.strip()
    except Exception:
        return 0, c.strip()


def _x_focus(gw, verify=False):
    """Give an override-redirect window real X keyboard focus.

    The WM never focuses such windows, so GtkEntry and our key-capture would
    stay dead. XSetInputFocus on the GDK window's XID is the only reliable way.
    """
    try:
        lib, dpy = _x_display()
        if not dpy:
            return False
        xid = gw.get_xid()
        lib.XSetInputFocus(dpy, ctypes.c_ulong(xid), 1, 0)  # RevertToPointerRoot
        lib.XFlush(dpy)
        if verify:
            cur = ctypes.c_ulong(0)
            rev = ctypes.c_int(0)
            lib.XGetInputFocus(dpy, ctypes.byref(cur), ctypes.byref(rev))
            return cur.value == xid
        return True
    except Exception as e:
        _log(f"x_focus failed: {type(e).__name__}: {e}")
        return False


def _pump_gui():
    """Let pending GTK events (FocusIn) run without re-entering main loop."""
    Gtk = _gtk()[0]
    for _ in range(3):
        if not Gtk.events_pending():
            break
        Gtk.main_iteration_do(False)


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

    right = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
    bar = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
    bar.set_margin_start(12); bar.set_margin_end(12)
    bar.set_margin_top(8); bar.set_margin_bottom(2)
    meta = Gtk.Label(label="")
    meta.set_xalign(0)
    meta.get_style_context().add_class("hint")
    bar.pack_start(meta, True, True, 0)
    polish_btn = Gtk.Button(label=T("v_polish"))
    polish_btn.get_style_context().add_class("rec")
    copy_btn = Gtk.Button(label=T("v_copy"))
    copy_btn.get_style_context().add_class("rec")
    audio_btn = Gtk.Button(label=T("v_audio"))
    audio_btn.get_style_context().add_class("rec")
    audio_btn.set_tooltip_text(T("v_audio_tip"))
    bar.pack_end(copy_btn, False, False, 0)
    bar.pack_end(polish_btn, False, False, 0)
    bar.pack_end(audio_btn, False, False, 0)
    right.pack_start(bar, False, False, 0)
    right.pack_start(sw_r, True, True, 0)
    paned.pack2(right, True, False)

    bot = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
    bot.set_margin_start(16); bot.set_margin_end(16); bot.set_margin_top(8); bot.set_margin_bottom(10)
    status = Gtk.Label(label=""); status.get_style_context().add_class("status"); status.set_xalign(0)
    bot.pack_start(status, True, True, 0)
    delbtn = Gtk.Button(label=T("v_delete")); delbtn.get_style_context().add_class("delbtn")
    bot.pack_end(delbtn, False, False, 0)
    page.pack_start(bot, False, False, 0)

    def on_download(_btn, ts):
        try:
            dst = download_audio(ts)
        except Exception as e:
            status.set_text(T("v_audio_fail", msg=f"{type(e).__name__}: {e}"[:60]))
            return
        if dst:
            status.set_text(T("v_audio_saved", path=dst))
            _notify(("原录音已保存：" if cfg.get("language") == "zh" else "Saved: ") + dst)
        else:
            status.set_text(T("v_audio_missing"))

    entries = list(reversed(history_entries()))   # newest first
    rows = []

    def reload_rows(reselect=0):
        # re-read: sync / another window may have changed it; newest first
        entries[:] = list(reversed(history_entries()))
        for r in rows:
            lst.remove(r)
        rows.clear()
        if not entries:
            row = Gtk.ListBoxRow(); row.add(Gtk.Label(label=T("v_empty"))); lst.add(row); rows.append(row)
        for i, (ts, text) in enumerate(entries):
            one = " ".join(text.split())
            row = Gtk.ListBoxRow()
            box_ = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
            lbl = Gtk.Label(label=f"{ts[5:16]}   {one[:34]}{'..' if len(one) > 34 else ''}")
            lbl.set_xalign(0); lbl.set_ellipsize(Pango.EllipsizeMode.END)
            box_.pack_start(lbl, True, True, 0)
            if os.path.exists(audio_path(ts)):
                ab = Gtk.Button()
                ab.set_relief(Gtk.ReliefStyle.NONE)
                ab.get_style_context().add_class("audiobtn")
                ab.set_tooltip_text(T("v_audio_tip"))
                icon = Gtk.Image.new_from_icon_name("audio-x-generic", Gtk.IconSize.BUTTON)
                ab.add(icon)
                ab.connect("clicked", on_download, ts)
                box_.pack_end(ab, False, False, 0)
            row.add(box_); row.idx = i; lst.add(row); rows.append(row)
        win.show_all()
        if entries:
            lst.select_row(rows[min(reselect, len(rows) - 1)])

    def sel_idx():
        r = lst.get_selected_row()
        return getattr(r, "idx", None) if r is not None else None

    def on_sel(_lb, row):
        if row is None or getattr(row, "idx", None) is None:
            return
        ts, text = entries[row.idx]
        meta.set_text(f"[{ts}]  共{len(text)}字")
        view.get_buffer().set_text(text)
        polish_btn.set_sensitive(bool(text.strip()))
        audio_btn.set_sensitive(os.path.exists(audio_path(ts)))

    def current_text():
        buf = view.get_buffer()
        return buf.get_text(buf.get_start_iter(), buf.get_end_iter(), False)

    def on_copy(*_):
        text = current_text().strip()
        if not text:
            return
        cb = Gtk.Clipboard.get(Gdk.SELECTION_CLIPBOARD)
        cb.set_text(text, -1)
        cb.store()
        status.set_text(T("v_copied_short", n=len(text)))

    def on_del(*_):
        i = sel_idx()
        if i is None or not entries: return
        ts, _t = entries[i]
        del entries[i]
        # entries is newest-first for display; write the file back chronologically
        history_rewrite(list(reversed(entries)))
        history_tombstone(ts)      # so a later sync won't bring it back
        try:
            os.remove(audio_path(ts))
        except Exception:
            pass
        reload_rows(); view.get_buffer().set_text(""); meta.set_text("")
        status.set_text(T("v_deleted", ts=ts, n=len(entries)))
        if rows and entries:
            lst.select_row(rows[min(i, len(entries) - 1)])

    def on_polish(*_):
        i = sel_idx()
        if i is None:
            return
        _ts, text = entries[i]
        if not text.strip():
            return
        polish_btn.set_sensitive(False)
        status.set_text(T("v_polishing"))

        def work():
            try:
                out = polish(cfg, text)
                if not out:
                    raise RuntimeError("empty result")
            except Exception as e:
                GLib.idle_add(_polish_done, None, f"{type(e).__name__}: {e}")
            else:
                GLib.idle_add(_polish_done, out, None)
        import threading
        threading.Thread(target=work, daemon=True).start()

    def _polish_done(out, err):
        polish_btn.set_sensitive(True)
        if err:
            status.set_text(T("v_polish_fail", msg=err[:60]))
            return False
        view.get_buffer().set_text(out)
        status.set_text(T("v_polished", n=len(out)))
        return False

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
    copy_btn.connect("clicked", on_copy)
    polish_btn.connect("clicked", on_polish)

    def on_audio_click(*_):
        i = sel_idx()
        if i is not None:
            on_download(audio_btn, entries[i][0])
    audio_btn.connect("clicked", on_audio_click)
    _HIST_RELOAD.append(reload_rows)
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
    button {{ font-size: {f(11)}pt; padding: 5px 12px; }}
    button.rec {{ padding: 3px 10px; font-size: {f(10)}pt; }}
    .hint {{ font-size: {f(9)}pt; color: #888888; }}
    .ok {{ font-size: {f(10)}pt; color: #0a7d32; }}
    .bad {{ font-size: {f(10)}pt; color: #c0392b; }}
    .acct {{ font-size: {f(11)}pt; font-weight: bold; color: #111111; }}
    .sock {{ font-family: monospace; font-size: {f(10)}pt; color: #555555; }}
    label.dim {{ font-size: {f(10)}pt; color: #8e8e93; }}
    button.sw {{ background: transparent; background-image: none; border: none;
                 padding: 0; margin: 0; min-width: 0; min-height: 0; box-shadow: none; }}
    button.sw:hover {{ background: transparent; }}
    box.sw-track {{ border-radius: 13px; }}
    box.sw-off {{ background: #e5e5ea; }}
    box.sw-on {{ background: #34c759; }}
    box.sw-knob {{ background: #ffffff; border-radius: 10px;
                   box-shadow: 0 1px 2px rgba(0,0,0,0.22); margin: 3px; }}
    /* iOS-style pill toggle: no theme surprises across Adwaita variants */
    button.pill {{ border: none; border-radius: 14px; padding: 5px 18px;
                   font-size: {f(11)}pt; font-weight: bold; }}
    button.pill-on {{ background: #34c759; color: #ffffff; }}
    button.pill-on:hover {{ background: #2fb350; }}
    button.pill-off {{ background: #e5e5ea; color: #555555; }}
    button.pill-off:hover {{ background: #d8d8de; }}
    /* font-size slider */
    scale trough {{ min-height: 6px; border-radius: 3px; background: #e2e2e7; }}
    scale highlight {{ background: #0a5fd8; border-radius: 3px; }}
    scale slider {{ min-width: 18px; min-height: 18px; border-radius: 9px;
                    background: #ffffff; border: 1px solid #b9b9c0; }}
    .pct {{ font-size: {f(12)}pt; font-weight: bold; color: #0a5fd8; }}
    separator {{ background: #ececf0; }}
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


def sw_toggle(active=True, on_change=None, width=46, height=26):
    """Compact iOS-style switch built from themed boxes (no cairo needed).

    Native Gtk.Switch inherits Adwaita's metrics, which is what made the old
    control a full-width green bar; drawing it ourselves from a rounded track
    plus a white knob keeps the look identical on every GTK theme.
    """
    Gtk, Gdk, _, _ = _gtk()
    btn = Gtk.ToggleButton()
    btn.set_relief(Gtk.ReliefStyle.NONE)
    btn.set_active(bool(active))
    btn.set_size_request(width, height)
    btn.get_style_context().add_class("sw")

    track = Gtk.Box()
    track.set_size_request(width, height)
    track.get_style_context().add_class("sw-track")
    knob = Gtk.Box()
    knob_size = height - 6
    knob.set_size_request(knob_size, knob_size)
    knob.set_halign(Gtk.Align.START)
    knob.set_valign(Gtk.Align.CENTER)
    knob.get_style_context().add_class("sw-knob")
    track.pack_start(knob, False, False, 0)
    btn.add(track)

    def paint():
        on = btn.get_active()
        tc = track.get_style_context()
        tc.remove_class("sw-on")
        tc.remove_class("sw-off")
        tc.add_class("sw-on" if on else "sw-off")
        knob.set_halign(Gtk.Align.END if on else Gtk.Align.START)
        return False

    def on_toggled(_b):
        paint()
        if on_change:
            on_change(btn.get_active())

    btn.connect("toggled", on_toggled)
    btn.get_active = btn.get_active          # keep GTK's getter
    btn.set_active = btn.set_active
    paint()
    return btn


def sw_row(active, label, on_change=None, label_cls=None):
    """Switch + status text, left aligned inside its grid cell."""
    Gtk, _, _, _ = _gtk()
    box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
    lbl = Gtk.Label(label=label)
    lbl.set_xalign(0)
    if label_cls:
        lbl.get_style_context().add_class(label_cls)
    sw = sw_toggle(active, on_change)
    box.pack_start(sw, False, False, 0)
    box.pack_start(lbl, False, False, 0)
    box.switch = sw
    box.label = lbl
    return box


def build_settings_page(cfg, win, nb):
    """Settings tab: font size (live), language, hotkeys (press-to-record),
    GitHub account + history sync, BYOK LLM, ASR socket."""
    Gtk, Gdk, Pango, GLib = _gtk()
    T = lambda k, **kw: tr(cfg, k, **kw)
    page = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)

    scroll = Gtk.ScrolledWindow()
    page.pack_start(scroll, True, True, 0)
    grid = Gtk.Grid(column_spacing=14, row_spacing=10, margin=22)
    scroll.add(grid)
    r = [0]

    def sect(text, top=16):
        lbl = Gtk.Label(label=text)
        lbl.set_xalign(0)
        lbl.get_style_context().add_class("sect")
        lbl.set_margin_top(top)
        grid.attach(lbl, 0, r[0], 3, 1)
        r[0] += 1

    def row(label, widget, hint=None):
        lbl = Gtk.Label(label=label)
        lbl.set_xalign(0)
        lbl.set_valign(Gtk.Align.CENTER)
        grid.attach(lbl, 0, r[0], 1, 1)
        if isinstance(widget, Gtk.Widget) and widget.get_halign() == Gtk.Align.FILL:
            grid.attach(widget, 1, r[0], 2, 1)
        else:
            grid.attach(widget, 1, r[0], 2, 1)
        r[0] += 1
        if hint:
            h = Gtk.Label(label=hint)
            h.set_xalign(0)
            h.set_line_wrap(True)
            h.get_style_context().add_class("hint")
            grid.attach(h, 1, r[0], 2, 1)
            r[0] += 1

    # ---------------- General: font size (live) ----------------
    sect(T("s_general"), top=0)
    STEPS = [0.75, 0.9, 1.0, 1.15, 1.3, 1.5, 1.75, 2.0]
    cur = [float(cfg.get("font_scale", 1.0))]
    idx0 = min(range(len(STEPS)), key=lambda i: abs(STEPS[i] - cur[0]))

    fs_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
    btn_minus = Gtk.Button(label="\u2212")
    btn_minus.set_size_request(38, -1)
    pct = Gtk.Label(label=f"{round(STEPS[idx0]*100)}%")
    pct.get_style_context().add_class("pct")
    pct.set_size_request(72, -1)
    pct.set_halign(Gtk.Align.END)
    btn_plus = Gtk.Button(label="+")
    btn_plus.set_size_request(38, -1)
    slider = Gtk.Scale.new_with_range(Gtk.Orientation.HORIZONTAL, 0, len(STEPS) - 1, 1)
    slider.set_draw_value(False)
    slider.set_size_request(240, -1)
    slider.set_increments(1, 1)
    slider.set_value(idx0)
    fs_box.pack_start(btn_minus, False, False, 0)
    fs_box.pack_start(slider, False, False, 0)
    fs_box.pack_start(btn_plus, False, False, 0)
    fs_box.pack_start(pct, False, False, 6)

    busy = [False]

    def apply_font(*_):
        i = int(round(slider.get_value()))
        i = max(0, min(len(STEPS) - 1, i))
        cur[0] = STEPS[i]
        pct.set_text(f"{round(cur[0]*100)}%")
        # live preview: restyle every open window right now, no save needed
        cfg["font_scale"] = cur[0]
        try:
            _apply_css(_main_css(cfg))
        except Exception as e:
            _log(f"css reload failed: {e}")

    def step(delta):
        def handler(*_):
            slider.set_value(min(len(STEPS) - 1, max(0, int(round(slider.get_value())) + delta)))
        return handler

    slider.connect("value-changed", apply_font)
    btn_minus.connect("clicked", step(-1))
    btn_plus.connect("clicked", step(+1))
    row(T("s_font"), fs_box, T("s_font_hint"))

    # ---------------- Language ----------------
    lang_combo = Gtk.ComboBoxText()
    lang_combo.append("zh", "中文")
    lang_combo.append("en", "English")
    lang_combo.set_active_id(cfg.get("language", "zh"))
    row(T("s_lang"), lang_combo)

    # ---------------- Keep original audio ----------------
    keep_on = sw_toggle(bool((cfg.get("history") or {}).get("keep_audio", True)))
    row(T("s_keep_audio"), keep_on, T("s_keep_audio_hint"))

    # ---------------- Hotkeys (press to record) ----------------
    sect(T("s_hotkeys"))
    hk_entries = {}
    capture = {"key": None, "prev": ""}

    def on_capture_key(widget, ev, k):
        if capture["key"] != k:
            return False
        _log(f"capture: keyval={Gdk.keyval_name(ev.keyval)} state={int(ev.state)}")
        if ev.keyval == Gdk.KEY_Escape:
            widget.set_text(capture["prev"])
            capture["key"] = None
            return True
        accel = accel_from_event(ev)
        if not accel:
            return True          # a bare modifier — keep waiting
        widget.set_text(accel)
        capture["key"] = None
        accel_lbl.set_text("")
        if "<" not in accel and not accel.startswith("F"):
            accel_lbl.set_text(T("s_hk_weak"))
        return True

    for key, label in (("record", T("s_hk_record")), ("history", T("s_hk_history")),
                       ("settings", T("s_hk_settings"))):
        box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        e = Gtk.Entry()
        e.set_text(cfg["hotkeys"].get(key, ""))
        e.set_width_chars(20)
        e.set_editable(False)
        e.set_can_focus(True)
        e.connect("key-press-event", on_capture_key, key)
        rec_btn = Gtk.Button(label=T("s_hk_capture"))
        rec_btn.get_style_context().add_class("rec")

        def start_capture(_b, _k=key, _e=None):
            _e = hk_entries[_k]
            gw = win.get_window()
            got = _x_focus(gw, verify=True) if gw else False
            _pump_gui()          # let the FocusIn land before grabbing the entry
            capture["key"] = _k
            capture["prev"] = _e.get_text()
            _e.set_text(T("s_hk_capturing"))
            _e.grab_focus()
            accel_lbl.set_text("")
            _log(f"capture: armed {_k} xfocused={got} entry_focus={_e.has_focus()}")
            return True

        rec_btn.connect("clicked", start_capture)
        hk_entries[key] = e
        box.pack_start(e, True, True, 0)
        box.pack_start(rec_btn, False, False, 0)
        row(label, box)
    accel_lbl = Gtk.Label(label="")
    accel_lbl.set_xalign(0)
    accel_lbl.get_style_context().add_class("hint")
    grid.attach(accel_lbl, 1, r[0], 2, 1)
    r[0] += 1
    hint = Gtk.Label(label=T("s_hk_hint"))
    hint.set_xalign(0)
    hint.get_style_context().add_class("hint")
    grid.attach(hint, 1, r[0], 2, 1)
    r[0] += 1
    apply_btn = Gtk.Button(label=T("s_hk_apply"))

    # ---------------- GitHub account + sync ----------------
    sect(T("s_sync"))
    acct_lbl = Gtk.Label(label="")
    acct_lbl.set_xalign(0)
    acct_lbl.get_style_context().add_class("acct")
    row("GitHub", acct_lbl)

    tok_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
    tok_e = Gtk.Entry()
    tok_e.set_visibility(False)
    tok_e.set_placeholder_text("ghp_\u2026 / github_pat_\u2026")
    login_btn = Gtk.Button(label=T("s_sync_login"))
    gh_btn = Gtk.Button(label=T("s_sync_gh"))
    tok_row.pack_start(tok_e, True, True, 0)
    tok_row.pack_start(login_btn, False, False, 0)
    tok_row.pack_start(gh_btn, False, False, 0)
    row(T("s_sync_token"), tok_row, T("s_sync_note"))

    sync_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
    sync_on = sw_toggle(bool((cfg.get("sync") or {}).get("enabled", False)))
    auto_on = sw_toggle(bool((cfg.get("sync") or {}).get("auto", True)))
    sync_btn = Gtk.Button(label=T("s_sync_now"))
    logout_btn = Gtk.Button(label=T("s_sync_logout"))
    def _lab(text, cls=None):
        l = Gtk.Label(label=text)
        l.set_xalign(0)
        if cls:
            l.get_style_context().add_class(cls)
        return l
    sync_box.pack_start(sync_on, False, False, 0)
    sync_box.pack_start(_lab(T("s_sync_enable")), False, False, 0)
    sync_box.pack_start(auto_on, False, False, 4)
    sync_box.pack_start(_lab(T("s_sync_auto")), False, False, 0)
    sync_box.pack_start(sync_btn, False, False, 0)
    sync_box.pack_start(logout_btn, False, False, 0)
    grid.attach(sync_box, 1, r[0], 2, 1)
    r[0] += 1

    signup = Gtk.LinkButton.new_with_label("https://github.com/signup", T("s_sync_signup"))
    grid.attach(signup, 1, r[0], 2, 1)
    r[0] += 1
    sync_lbl = Gtk.Label(label="")
    sync_lbl.set_xalign(0)
    sync_lbl.get_style_context().add_class("ok")
    grid.attach(sync_lbl, 1, r[0], 2, 1)
    r[0] += 1

    def refresh_acct():
        c = creds_load()
        acct_lbl.set_text(T("s_sync_on", login=c.get("login") or "") if c else T("s_sync_off"))
        acct_lbl.get_style_context().remove_class("ok")
        acct_lbl.get_style_context().remove_class("bad")
        acct_lbl.get_style_context().add_class("ok" if c else "bad")
        login_btn.set_sensitive(not bool(c))
        gh_btn.set_sensitive(not bool(c))
        logout_btn.set_sensitive(bool(c))
        tok_e.set_sensitive(not bool(c))
        sync_btn.set_sensitive(bool(c))

    def do_signin(token, quiet=False):
        token = (token or "").strip()
        if not token:
            sync_lbl.set_text("token 为空")
            return False
        sync_lbl.set_text("\u2026")
        try:
            u = _gh("GET", "/user", token)
        except Exception as e:
            sync_lbl.set_text("登录失败：" + str(e)[:120])
            sync_lbl.get_style_context().add_class("bad")
            return False
        creds_save(token, u.get("login", ""))
        cfg.setdefault("sync", {})["enabled"] = True
        save_config(cfg)
        sync_on.set_active(True)
        tok_e.set_text("")
        refresh_acct()
        ok, msg = sync_now(quiet=True)
        sync_lbl.set_text(msg if ok == 0 else ("同步失败：" + msg[:120]))
        reload_history_views()
        return True

    def do_sync(*_):
        sync_lbl.set_text("\u2026")
        import threading

        def work():
            ok, msg = sync_now(quiet=True)
            def done():
                sync_lbl.set_text(msg if ok == 0 else ("同步失败：" + msg[:140]))
                sync_lbl.get_style_context().remove_class("ok")
                sync_lbl.get_style_context().remove_class("bad")
                sync_lbl.get_style_context().add_class("ok" if ok == 0 else "bad")
                reload_history_views()
                return False
            GLib.idle_add(done)
        threading.Thread(target=work, daemon=True).start()

    def do_logout(*_):
        creds_clear()
        cfg.setdefault("sync", {})["gist_id"] = ""
        cfg["sync"]["enabled"] = False
        save_config(cfg)
        sync_on.set_active(False)
        sync_lbl.set_text("已退出登录")
        refresh_acct()

    gh_btn.connect("clicked", lambda *_: do_signin(gh_token_from_cli()))
    login_btn.connect("clicked", lambda *_: do_signin(tok_e.get_text()))
    tok_e.connect("activate", lambda *_: do_signin(tok_e.get_text()))
    sync_btn.connect("clicked", do_sync)
    logout_btn.connect("clicked", do_logout)
    refresh_acct()

    # ---------------- LLM (BYOK) ----------------
    sect(T("s_llm"))
    llm_lbl = Gtk.Label(label=T("s_llm_on"))
    llm_lbl.set_xalign(0)
    llm_lbl.get_style_context().add_class("ok")

    def on_llm(v):
        llm_lbl.set_text(T("s_llm_on") if v else T("s_llm_off"))
        ctx = llm_lbl.get_style_context()
        ctx.remove_class("ok")
        ctx.remove_class("dim")
        ctx.add_class("ok" if v else "dim")

    llm_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
    llm_on = sw_toggle(bool(cfg["llm"].get("enabled", True)), on_llm)
    llm_box.pack_start(llm_on, False, False, 0)
    llm_box.pack_start(llm_lbl, False, False, 0)
    if not cfg["llm"].get("enabled", True):
        llm_lbl.set_text(T("s_llm_off"))
        llm_lbl.get_style_context().remove_class("ok")
        llm_lbl.get_style_context().add_class("dim")
    row(T("s_llm_enable"), llm_box)

    prov = Gtk.ComboBoxText()
    prov.append("", "\u2014")
    for name in LLM_PRESETS:
        prov.append(name, name)
    prov.set_active_id(cfg["llm"].get("provider", "custom") or "custom")
    base_e = Gtk.Entry()
    base_e.set_text(cfg["llm"].get("base_url", ""))
    base_e.set_width_chars(46)
    model_e = Gtk.Entry()
    model_e.set_text(cfg["llm"].get("model", ""))
    model_e.set_width_chars(26)
    key_e = Gtk.Entry()
    key_e.set_visibility(False)
    # Do not preload the key into the widget: an empty field means "keep as
    # is", and the real key should never sit in an editable control.
    if (cfg["llm"].get("api_key") or "").strip():
        key_e.set_placeholder_text(T("s_key_set"))
    else:
        key_e.set_placeholder_text("sk-\u2026")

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
    test_lbl = Gtk.Label(label="")
    test_lbl.set_xalign(0)
    test_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
    test_box.pack_start(test_btn, False, False, 0)
    test_box.pack_start(test_lbl, False, False, 0)
    grid.attach(test_box, 1, r[0], 2, 1)
    r[0] += 1

    lvl = Gtk.ComboBoxText()
    lvl.append("light", T("s_lvl_light"))
    lvl.append("standard", T("s_lvl_standard"))
    lvl.append("deep", T("s_lvl_deep"))
    lvl.set_active_id(cfg["llm"].get("polish_level", "standard"))
    row(T("s_llm_level"), lvl, T("s_llm_level_hint"))
    gist_on = sw_toggle(bool(cfg["llm"].get("gist", False)))
    row(T("s_llm_gist"), gist_on, T("s_llm_gist_hint"))

    # ---------------- ASR ----------------
    # ---------------- Word corrections (learned vocabulary) ----------------
    sect(T("s_vocab"))
    vocab_box = Gtk.ListBox()
    vocab_box.set_selection_mode(Gtk.SelectionMode.SINGLE)
    vocab_sw = Gtk.ScrolledWindow()
    vocab_sw.set_size_request(-1, 110)
    vocab_sw.add(vocab_box)
    grid.attach(vocab_sw, 1, r[0], 2, 1)
    r[0] += 1
    vocab_hint = Gtk.Label(label=T("s_vocab_hint"))
    vocab_hint.set_xalign(0)
    vocab_hint.get_style_context().add_class("hint")
    grid.attach(vocab_hint, 1, r[0], 2, 1)
    r[0] += 1

    def vocab_reload():
        for child in vocab_box.get_children():
            vocab_box.remove(child)
        pairs = corrections_load()
        if not pairs:
            row_ = Gtk.ListBoxRow()
            row_.add(Gtk.Label(label=T("s_vocab_empty")))
            vocab_box.add(row_)
        for p_ in pairs[-40:][::-1]:
            row_ = Gtk.ListBoxRow()
            st_ = "生效" if p_.get("status", "active") == "active" else "待确认"
            lbl = Gtk.Label(
                label=f"[{st_}] {p_['wrong']} → {p_['right']}  ×{p_.get('count', 1)}  命中{p_.get('hits', 0)}")
            lbl.set_xalign(0)
            row_.add(lbl)
            row_.wrong = p_["wrong"]
            row_.status = p_.get("status", "active")
            vocab_box.add(row_)
        vocab_box.show_all()
    vocab_reload()

    def vocab_del(*_):
        row_ = vocab_box.get_selected_row()
        wrong = getattr(row_, "wrong", None) if row_ else None
        if not wrong:
            return
        correction_remove(wrong)
        vocab_reload()
        msg.set_text(T("s_vocab_deleted") + "：" + wrong)

    def vocab_clear(*_):
        corrections_save([])
        vocab_reload()
        msg.set_text(T("s_vocab_cleared"))

    def vocab_toggle(*_):
        row_ = vocab_box.get_selected_row()
        wrong = getattr(row_, "wrong", None) if row_ else None
        if not wrong:
            return
        cur = getattr(row_, "status", "active")
        correction_set_status(wrong, "candidate" if cur == "active" else "active")
        vocab_reload()

    vocab_btns = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
    vtg = Gtk.Button(label=T("s_vocab_toggle"))
    vdel = Gtk.Button(label=T("s_vocab_del"))
    vclr = Gtk.Button(label=T("s_vocab_clear"))
    vtg.connect("clicked", vocab_toggle)
    vdel.connect("clicked", vocab_del)
    vclr.connect("clicked", vocab_clear)
    vocab_btns.pack_start(vtg, False, False, 0)
    vocab_btns.pack_start(vdel, False, False, 0)
    vocab_btns.pack_start(vclr, False, False, 0)
    grid.attach(vocab_btns, 1, r[0], 1, 1)
    r[0] += 1

    sect(T("s_asr"))
    sock_e = Gtk.Entry()
    sock_e.set_text(cfg["asr"].get("socket", ""))
    sock_e.set_width_chars(48)
    sock_e.get_style_context().add_class("sock")
    row("socket", sock_e)

    mic_combo = Gtk.ComboBoxText()
    mic_combo.append("", T("s_mic_default"))
    for label, dev in list_capture_devices():
        mic_combo.append(dev, label)
    cur_dev = (cfg["asr"].get("device") or "").strip()
    mic_combo.set_active_id(cur_dev)
    if cur_dev and mic_combo.get_active_id() is None:
        mic_combo.append(cur_dev, cur_dev)
        mic_combo.set_active_id(cur_dev)
    row(T("s_mic"), mic_combo, T("s_mic_hint"))

    # ---------------- footer ----------------
    foot = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
    foot.set_margin_start(16)
    foot.set_margin_end(16)
    foot.set_margin_top(10)
    foot.set_margin_bottom(14)
    msg = Gtk.Label(label="")
    msg.set_xalign(0)
    foot.pack_start(msg, True, True, 0)
    cancel = Gtk.Button(label=T("s_cancel"))
    cancel.connect("clicked", lambda *_: win.destroy())
    save = Gtk.Button(label=T("s_save"))
    foot.pack_end(save, False, False, 0)
    foot.pack_end(apply_btn, False, False, 0)
    foot.pack_end(cancel, False, False, 0)
    page.pack_start(foot, False, False, 0)

    def collect():
        new = json.loads(json.dumps(cfg))
        new["font_scale"] = cur[0]
        new["language"] = lang_combo.get_active_id() or "zh"
        for k, e in hk_entries.items():
            t = e.get_text().strip()
            if t and "\u2026" not in t and t != T("s_hk_capturing"):
                new["hotkeys"][k] = t
        new["llm"].update({
            "enabled": llm_on.get_active(),
            "polish_level": lvl.get_active_id() or "standard",
            "gist": gist_on.get_active(),
            "provider": prov.get_active_id() or "custom",
            "base_url": base_e.get_text().strip(),
            "model": model_e.get_text().strip(),
        })
        # Never clobber a working key with an empty field: the entry shows a
        # placeholder, so "left blank" means "keep the stored key".
        typed_key = key_e.get_text().strip()
        if typed_key and "\u2026" not in typed_key:
            new["llm"]["api_key"] = typed_key
        new["asr"]["socket"] = sock_e.get_text().strip()
        new["asr"]["device"] = (mic_combo.get_active_id() or "").strip()
        new.setdefault("history", {})
        new["history"]["keep_audio"] = keep_on.get_active()
        new["history"].setdefault("max_audio", 300)
        old_sync = new.get("sync") or {}
        new["sync"] = {
            "enabled": sync_on.get_active(),
            "auto": auto_on.get_active(),
            "proxy": old_sync.get("proxy", "") or "",
            "gist_id": old_sync.get("gist_id", "") or "",
        }
        return new

    def do_test(*_):
        test_lbl.set_text("\u2026")
        ok, m = llm_test(collect())
        test_lbl.set_text(("OK: " + m) if ok else ("FAIL: " + m))
        test_lbl.get_style_context().remove_class("ok")
        test_lbl.get_style_context().remove_class("bad")
        test_lbl.get_style_context().add_class("ok" if ok else "bad")

    def do_apply_hk(*_):
        install(collect(), quiet=True)
        msg.set_text(T("s_hk_applied"))
        msg.get_style_context().add_class("ok")

    def do_save(*_):
        new = collect()
        save_config(new)
        cfg.clear()
        cfg.update(new)
        _apply_css(_main_css(cfg))
        msg.set_text(T("s_saved"))
        msg.get_style_context().remove_class("bad")
        msg.get_style_context().add_class("ok")
        install(new, quiet=True)
        refresh_acct()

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

    def on_button(_w, ev):
        # An override-redirect window never receives focus from the WM, so text
        # fields and key capture would be dead. Take focus ourselves on click.
        gw = win.get_window()
        if gw:
            _x_focus(gw)
        return False
    win.add_events(Gdk.EventMask.BUTTON_PRESS_MASK)
    win.connect("button-press-event", on_button)

    win.show_all()
    nb.set_current_page(1 if tab == "settings" else 0)  # must come AFTER show_all
    _log(f"run_main tab={tab!r} pages={nb.get_n_pages()} current={nb.get_current_page()}")
    win.present_with_time(Gtk.get_current_event_time() or 0)

    def take_focus_once():
        gw = win.get_window()
        if gw:
            ok = _x_focus(gw, verify=True)
            _log(f"take_focus: {ok}")
        return False
    GLib.timeout_add(150, take_focus_once)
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
    """Write a tiny shell wrapper so the hotkey always uses the right python.

    Everything the wrapper prints is appended to a log: when a hotkey entry
    dies mid-way, its traceback is the only evidence we get.
    """
    os.makedirs(os.path.dirname(path_script), exist_ok=True)
    with open(path_script, "w") as f:
        f.write(f'#!/bin/sh\n'
                f'export DISPLAY="${{DISPLAY:-:0}}"\n'
                f'LOG="${{SPEAKTYPE_LOG:-/tmp/speaktype-record.log}}"\n'
                f'PY="{py}"\n[ -x "$PY" ] || PY=python3\n'
                f'printf -- \'--- %s %s\\n\' "$(date -Is)" "$*" >> "$LOG"\n'
                f'exec "$PY" "{script}" {cmd} "$@" >> "$LOG" 2>&1\n')
    os.chmod(path_script, 0o755)
    return path_script


def install(cfg, quiet=False):
    """Install wrapper scripts and register GNOME custom keybindings."""
    bindir = _home(".local", "bin")
    script = os.path.abspath(__file__)
    py_gui = _python_with(["gi"])
    py_tk = _python_with(["tkinter"])
    rec_hotkey = (cfg["hotkeys"].get("record") or "").strip()
    bare = _is_bare_modifier(rec_hotkey)     # e.g. right Alt -> own grabber
    jobs = {
        "record":   (_wrapper(os.path.join(bindir, "speaktype-f9.sh"), "record", py_tk, script),
                     "" if bare else rec_hotkey, "speaktype-record"),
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

    if bare:
        # Right Alt etc.: no GNOME binding; run the passive grabber instead.
        rec_path = f"{KBASE}speaktype-record/"
        if rec_path in listing:
            old_b = _gget(f"{KB_SCHEMA}:{rec_path}", "binding").strip("'")
            if old_b:
                _gset(f"{KB_SCHEMA}:{rec_path}", "binding", "''")
                retired.append(f"speaktype-record ({old_b})")
        wpath = _wrapper(os.path.join(bindir, "speaktype-altwatch.sh"), "altwatch",
                         _python_with(["tkinter"]), script)
        _write_altwatch_autostart(wpath)
        if not _altwatch_alive():
            _stop_altwatch()
            subprocess.Popen([wpath], stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL, start_new_session=True)
            time.sleep(0.4)
        if not quiet:
            print(f"record hotkey {rec_hotkey!r} is a bare modifier -> "
                  f"passive grabber {wpath} (+ autostart)")
    else:
        _remove_altwatch_autostart()
        _stop_altwatch()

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
    for p in (WAV_FILE, WAV_TMP_FILE, PROG_FILE, STOP_FILE):
        try:
            os.remove(p)
        except Exception:
            pass
    _save_target()            # focus window + app class, for the paste later
    # Keep the recorder's stderr: a dead --target prints a clear PulseAudio
    # error that used to vanish into DEVNULL, hiding the real cause for days.
    rec_log = open(RECORDER_LOG, "a")
    proc = subprocess.Popen(_recorder_cmd(cfg), stdout=rec_log, stderr=rec_log)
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


def cancel_recording(cfg, now, quiet=False):
    """Esc = throw the clip away: no ASR, no polish, no paste, no history.

    Deliberately not serialized by _lock_toggle: cancellation should win even
    while the normal stop path is busy; it only touches files it owns.
    """
    open(STOP_FILE, "w").write(str(now))     # arm the same post-stop cooldown
    _kill_esc_grabber()
    if not os.path.exists(STATE_FILE):
        return 0
    os.remove(STATE_FILE)
    rec_pid = 0
    try:
        rec_pid = int(open(PID_FILE).read().strip())
        os.kill(rec_pid, 2)                  # SIGINT -> pw-record flushes and exits
    except Exception:
        pass
    # wait for the recorder to actually exit, otherwise it can write the wav back
    for _ in range(30):
        if not rec_pid:
            break
        try:
            os.kill(rec_pid, 0)
        except OSError:
            break
        time.sleep(0.05)
    for f in (WAV_FILE, WAV_TMP_FILE, PROG_FILE):
        try:
            os.remove(f)
        except Exception:
            pass
    result_write("cancel")
    if not quiet:
        _notify("已取消，这段录音已丢弃" if cfg["language"] == "zh"
                else "Cancelled — clip discarded")
    _log("cancel: clip discarded, no ASR/polish/paste")
    return 0


def _stop_recording(cfg, now):
    open(STOP_FILE, "w").write(str(now))  # cooldown marker — see record_toggle
    _kill_esc_grabber()
    if not os.path.exists(STATE_FILE):
        return 0
    os.remove(STATE_FILE)
    start = _read_ms(START_FILE)
    dur = now - start
    rec_pid = 0
    if os.path.exists(PID_FILE):
        try:
            rec_pid = int(open(PID_FILE).read().strip())
            os.kill(rec_pid, 2)  # SIGINT -> recorder flushes & finalizes WAV header
        except Exception:
            pass
    # The recorder must exit before we read the file: only on a clean exit does
    # it backfill the RIFF/data sizes. Reading earlier yields a placeholder
    # ~2.1e9-frame header (the OOM trigger).
    _wait_pid_gone(rec_pid)
    if dur < 800:
        _notify("录音太短，已忽略" if cfg["language"] == "zh" else "Too short, ignored")
        for p in (WAV_FILE, WAV_TMP_FILE, PROG_FILE):
            try:
                os.remove(p)
            except Exception:
                pass
        return 0
    # Publish only a header-valid WAV to the stable path other tools read.
    if not _publish_wav():
        _notify("录音文件无效，已丢弃" if cfg["language"] == "zh" else "Invalid clip discarded")
        for p in (WAV_FILE, WAV_TMP_FILE, PROG_FILE):
            try:
                os.remove(p)
            except Exception:
                pass
        result_write("error", 0)
        return 1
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


def _is_bare_modifier(accel):
    """True when the accelerator is just a modifier key (e.g. right Alt).

    GNOME custom keybindings silently refuse those, so they need our own
    passive grabber (altwatch) instead.
    """
    tail = re.sub(r"<[^>]+>", "", accel or "").strip()
    if not tail:
        return True
    return tail in {"Alt_L", "Alt_R", "Control_L", "Control_R", "Shift_L",
                    "Shift_R", "Super_L", "Super_R", "Meta_L", "Meta_R",
                    "ISO_Level3_Shift", "Caps_Lock", "Hyper_L", "Hyper_R"}


def _write_altwatch_autostart(script):
    os.makedirs(AUTOSTART_DIR, exist_ok=True)
    with open(AUTOSTART_FILE, "w") as f:
        f.write("[Desktop Entry]\nType=Application\nName=SpeakType hotkey watcher\n"
                f"Exec={script}\nX-GNOME-Autostart-enabled=true\nNoDisplay=true\n")


def _remove_altwatch_autostart():
    try:
        os.remove(AUTOSTART_FILE)
    except Exception:
        pass


def _altwatch_alive():
    try:
        pid = int(open(WATCH_PID_FILE).read().strip())
        with open(f"/proc/{pid}/cmdline", "rb") as f:
            return b"altwatch" in f.read()
    except Exception:
        return False


def _stop_altwatch():
    try:
        os.kill(int(open(WATCH_PID_FILE).read().strip()), 15)
    except Exception:
        pass
    try:
        os.remove(WATCH_PID_FILE)
    except Exception:
        pass


def altwatch(cfg):
    """Persistent passive grab of a bare-modifier hotkey (e.g. right Alt).

    Modifier-only accelerators can't be registered as GNOME custom keybindings,
    so we grab the key on the root window ourselves and toggle from here.
    Pressing the key just fires `record`; the real debounce lives in
    record_toggle, so holding the key does not double-trigger.
    """
    import ctypes
    import ctypes.util
    if os.environ.get("XDG_SESSION_TYPE") == "wayland":
        _log("altwatch: wayland — passive key grabs unsupported, hotkey unavailable")
        return 1
    if not os.environ.get("DISPLAY"):
        return 1
    try:
        x11 = ctypes.CDLL(ctypes.util.find_library("X11") or "libX11.so.6")
    except OSError:
        _log("altwatch: libX11 not available")
        return 1
    x11.XOpenDisplay.restype = ctypes.c_void_p
    x11.XOpenDisplay.argtypes = [ctypes.c_char_p]
    dpy = x11.XOpenDisplay(None)
    if not dpy:
        return 1
    d = ctypes.c_void_p(dpy)
    x11.XDefaultRootWindow.restype = ctypes.c_ulong
    x11.XDefaultRootWindow.argtypes = [ctypes.c_void_p]
    root = x11.XDefaultRootWindow(d)
    x11.XStringToKeysym.restype = ctypes.c_ulong
    x11.XStringToKeysym.argtypes = [ctypes.c_char_p]
    x11.XKeysymToKeycode.restype = ctypes.c_ubyte
    x11.XKeysymToKeycode.argtypes = [ctypes.c_void_p, ctypes.c_ulong]
    x11.XSetErrorHandler(ctypes.CFUNCTYPE(ctypes.c_int, ctypes.c_void_p, ctypes.c_void_p)(lambda _d, _e: 0))
    # The configured key, plus AltGr-style variants of the right Alt.
    names = []
    tail = re.sub(r"<[^>]+>", "", cfg["hotkeys"].get("record", "") or "").strip() or "Alt_R"
    for n in (tail, "Alt_R", "ISO_Level3_Shift", "Meta_R"):
        if n not in names:
            names.append(n)
    keycodes = []
    for n in names:
        ks = x11.XStringToKeysym(n.encode())
        kc = int(x11.XKeysymToKeycode(d, ks)) if ks else 0
        if kc and kc not in keycodes:
            keycodes.append(kc)
    if not keycodes:
        _log("altwatch: no keycode for " + tail)
        return 1
    AnyModifier, Async = 1 << 15, 1
    x11.XGrabKey.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_uint,
                             ctypes.c_ulong, ctypes.c_int, ctypes.c_int, ctypes.c_int]
    x11.XUngrabKey.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_uint, ctypes.c_ulong]
    for kc in keycodes:
        x11.XGrabKey(d, kc, AnyModifier, root, 1, Async, Async)
    x11.XSync(d, 0)
    open(WATCH_PID_FILE, "w").write(str(os.getpid()))
    x11.XPending.argtypes = [ctypes.c_void_p]
    x11.XNextEvent.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    ev = ctypes.create_string_buffer(192)  # sizeof(XEvent)
    _log(f"altwatch: armed {names!r} keycodes={keycodes}")
    try:
        while True:
            if x11.XPending(d):
                x11.XNextEvent(d, ctypes.byref(ev))
                etype = ctypes.cast(ev, ctypes.POINTER(ctypes.c_int))[0] & 0x7F
                if etype == 2:  # KeyPress (mask against core events)
                    _log("altwatch: hotkey pressed")
                    subprocess.Popen([sys.executable, os.path.abspath(__file__), "record"],
                                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            else:
                time.sleep(0.05)
    finally:
        for kc in keycodes:
            x11.XUngrabKey(d, kc, AnyModifier, root)
        x11.XCloseDisplay(d)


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
                    _log("escwait: Esc pressed -> cancel")
                    subprocess.Popen([sys.executable, os.path.abspath(__file__), "cancel"],
                                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                    return 0
            else:
                time.sleep(0.05)
    finally:
        x11.XUngrabKey(dpy_p, esc_kc, AnyModifier, root)
        x11.XCloseDisplay(dpy_p)
    return 0


def _spawn_bg_polish(cfg, raw, cleaned, ts):
    """Detached child that finishes polish after dictation already pasted.

    _process() runs in a one-shot CLI process that exits as soon as the paste
    is done, so an in-process thread would be killed. This child owns its own
    lifetime (start_new_session) and syncs everything back when it finishes.
    """
    try:
        ctx = os.path.join(RUN_DIR, f"{APP}-bgp-{ts}.json")
        with open(ctx, "w", encoding="utf-8") as f:
            json.dump({"ts": ts, "raw": raw, "cleaned": cleaned}, f,
                      ensure_ascii=False)
        subprocess.Popen(
            [sys.executable, os.path.abspath(__file__), "bg-polish", ctx],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            start_new_session=True)
        _log(f"bg-polish: spawned for {ts}")
    except Exception as e:
        _log(f"bg-polish spawn failed: {e}")


def cmd_bg_polish(cfg, ctx_path):
    """Post-paste polish: refresh the history entry and the clipboard."""
    try:
        with open(ctx_path, encoding="utf-8") as f:
            ctx = json.load(f)
    except Exception as e:
        _log(f"bg-polish: bad context {ctx_path}: {e}")
        return 1
    try:
        os.remove(ctx_path)
    except Exception:
        pass
    ts, raw, cleaned = ctx.get("ts"), ctx.get("raw"), ctx.get("cleaned")
    if not (ts and raw and cleaned):
        return 1
    t0 = time.time()
    try:
        out = polish(cfg, raw)
    except Exception as e:
        _log(f"bg-polish: {type(e).__name__}: {e}")
        return 1
    _log(f"bg-polish: polished in {time.time()-t0:.1f}s ({len(out or '')} chars)")
    body = polish_guard(cleaned, out, cfg["llm"].get("polish_level", "standard"))
    if not body:
        _log("bg-polish: rejected by guard, keeping cleaned text")
        return 0
    out = apply_corrections(tidy_spacing(body))
    if out == cleaned:
        _log("bg-polish: no improvement")
        return 0
    try:
        ents = history_entries()
        if any(t == ts for t, _ in ents):
            history_rewrite([(t, out if t == ts else x) for t, x in ents])
            _log(f"bg-polish: history updated for {ts}")
    except Exception as e:
        _log(f"bg-polish: history update failed: {e}")
    upgraded = False
    try:
        cur = clip_read().decode("utf-8", "replace").strip()
        if cur and cur == cleaned.strip():
            if clip_write(out.encode()):
                with open(PASTED_FILE, "w", encoding="utf-8") as f:
                    f.write(out)
                upgraded = True
                _log("bg-polish: clipboard upgraded")
    except Exception as e:
        _log(f"bg-polish: clipboard failed: {e}")
    zh = (cfg.get("language") or "zh") == "zh"
    if upgraded:
        _notify("已润色：按 Ctrl+V 覆盖即可" if zh else "Polished — Ctrl+V to refresh")
    else:
        _notify("已润色：历史记录已更新" if zh else "Polished version saved to history")
    return 0


def _polish_with_deadline(cfg, raw, cleaned, deadline_ms):
    """Run polish in a daemon thread; return (result_or_None, queue).

    Gives the LLM `deadline_ms` to produce a polished version. The caller can
    either use the result synchronously (fast gateway, best quality) or fall
    back to `cleaned` and let `_polish_background` finish the job later.
    """
    import queue as _queue
    import threading
    q = _queue.Queue(maxsize=1)

    def work():
        try:
            q.put(polish(cfg, raw,
                     progress_cb=lambda d, t: progress_write("polish", d, t)))
        except Exception as e:
            _log(f"polish worker failed: {type(e).__name__}: {e}")
            q.put(None)

    th = threading.Thread(target=work, daemon=True)
    th.start()
    try:
        return q.get(timeout=max(0.5, deadline_ms / 1000.0)), q
    except _queue.Empty:
        return None, q


def _process(cfg):
    try:
        raw = transcribe_file(cfg, WAV_FILE)
    except SilentAudio as e:
        # No real signal in the clip — do NOT paste anything. Tell the user why.
        _log(f"silent clip rejected: {e.detail}")
        print(f"[silent] rejected: {e.detail}", file=sys.stderr)
        kind, _detail = mic_health(WAV_FILE)
        _log(f"mic health: {kind}")
        result_write("silent")
        zh = cfg["language"] == "zh"
        if kind == "dead":
            _notify("没检测到声音（输入几乎为零）— 麦克风可能被静音或未接"
                    if zh else "No audio (input near zero) — mic muted or unplugged")
        elif kind == "noise":
            _notify("没检测到声音（只有底噪，没有语音）— 换麦克风或检查硬件"
                    if zh else "No speech, only floor noise — check/replace the mic")
        else:
            _notify("没检测到声音（信号太弱）— 靠近麦克风说话或调高输入增益"
                    if zh else "Audio too weak — speak closer or raise input gain")
        return 0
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
    # Deadline pattern: a healthy gateway answers in a few seconds, so wait for
    # polish a short time, then paste whatever we have. A stall never blocks
    # dictation; the polish still lands in the background when it is ready.
    cleaned = speech_clean(raw)
    llm = cfg["llm"]
    want_llm = (llm.get("enabled", True) and llm.get("base_url") and llm.get("model")
                and len(cleaned) >= int(llm.get("min_chars", 12)))
    polished = None
    if want_llm:
        polished, pq = _polish_with_deadline(
            cfg, raw, cleaned, int(llm.get("polish_deadline_ms", 12000)))
    base = polished if polished else cleaned
    fixed = apply_corrections(base)
    if fixed != base:
        print(f"[vocab] {fixed}")
    final = fixed
    print(f"[final] {final}")
    if not final:
        result_write("empty")
        return 0
    # Save to history BEFORE pasting: a paste failure must never lose the text.
    ts = history_append(final)
    if (cfg.get("history") or {}).get("keep_audio", True):
        kept = save_audio(ts, cfg)
        if kept:
            print(f"[audio] kept {kept}")
    if os.environ.get("SPEAKTYPE_DRY_RUN") == "1":
        print("[dry-run] not pasted")
    else:
        try:
            type_text(final, cfg)
            print("[typed]")
            # The polish did not beat the deadline: let it finish in the
            # background and upgrade history + clipboard when it lands.
            if want_llm and polished is None:
                _spawn_bg_polish(cfg, raw, cleaned, ts)
            if cfg.get("learn", {}).get("enabled", True):
                try:
                    with open(PASTED_FILE, "w", encoding="utf-8") as f:
                        f.write(final)
                    subprocess.Popen([sys.executable, os.path.abspath(__file__), "learnwatch"],
                                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                     start_new_session=True)
                except Exception as e:
                    _log(f"learnwatch spawn failed: {e}")
        except Exception as e:
            _log(f"paste failed: {type(e).__name__}: {e}")
            print(f"paste failed: {type(e).__name__}: {e}", file=sys.stderr)
    try:
        sync_auto_trigger()          # fire-and-forget cloud sync, throttled
    except Exception as e:
        _log(f"sync trigger failed: {e}")
    result_write("ok", len(final))
    return 0


# ----------------------------------------------------------------------------
# CLI
# ----------------------------------------------------------------------------
def cmd_micdiag(cfg, seconds=4):
    """Record N seconds, report levels, classify mic health, list devices."""
    print(f"recording {seconds}s… speak now", flush=True)
    rec_log = open(RECORDER_LOG, "a")
    p = subprocess.Popen(_recorder_cmd(cfg), stdout=rec_log, stderr=rec_log)
    time.sleep(seconds)
    p.send_signal(2)
    _wait_pid_gone(p.pid)
    if not _publish_wav():
        print("FAIL: recorder produced an invalid WAV header")
        return 1
    lvl = _wav_levels(WAV_FILE)
    if not lvl:
        print("FAIL: could not read the captured WAV")
        return 1
    peak, rms, voiced = lvl
    print(f"levels: peak={int(peak)} rms={int(rms)} voiced={voiced:.2%}")
    kind, detail = mic_health(WAV_FILE)
    print(f"health: {kind}  ({detail})")
    print("capture devices:")
    devs = list_capture_devices()
    if not devs:
        print("  (none found via arecord -l)")
    for label, dev in devs:
        print(f"  {dev}  —  {label}")
    cur = (cfg["asr"].get("device") or "").strip()
    print(f"configured device: {cur or '<PipeWire default>'}")
    if kind == "noise":
        print("suggestion: only floor noise, no speech — check/replace the mic")
    elif kind == "dead":
        print("suggestion: input near zero — mic muted or unplugged")
    elif kind == "weak":
        print("suggestion: signal too weak — speak closer or raise input gain")
    else:
        print("suggestion: mic looks OK; if rejection persists, check the engine")
    return 0


def cmd_test(cfg, seconds):
    """Record N seconds then transcribe (no paste) — health check."""
    print(f"recording {seconds}s… speak now")
    rec_log = open(RECORDER_LOG, "a")
    p = subprocess.Popen(_recorder_cmd(cfg), stdout=rec_log, stderr=rec_log)
    time.sleep(seconds)
    p.send_signal(2)
    _wait_pid_gone(p.pid)
    if not _publish_wav():
        print("FAIL: recorder produced an invalid WAV header")
        return 1
    # report what we actually captured, so a dead mic is obvious in `test`
    try:
        lvl = _wav_levels(WAV_FILE)
        if lvl:
            print(f"levels: peak={int(lvl[0])} rms={int(lvl[1])} voiced={lvl[2]:.1%}")
    except Exception:
        pass
    try:
        raw = transcribe_file(cfg, WAV_FILE)
    except SilentAudio as e:
        print(f"SILENT: no usable audio ({e.detail}) — nothing sent to ASR")
        print("check recorder stderr: " + RECORDER_LOG)
        return 2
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
    sub.add_parser("cancel", help="discard the current recording (no ASR/paste)")
    sub.add_parser("learnwatch", help="internal: watch clipboard for user edits after a paste")
    p_bgp = sub.add_parser("bg-polish", help="internal: finish polishing after the paste")
    p_bgp.add_argument("ctx")
    sub.add_parser("learn", help="learn corrections from the clipboard against the last paste")
    sub.add_parser("escwait", help="internal: grab Esc while recording")
    sub.add_parser("altwatch", help="internal: persistent grab of a bare-modifier hotkey")
    sub.add_parser("overlay", help="recording overlay window")
    sub.add_parser("history", help="history viewer")
    sub.add_parser("settings", help="settings window")
    p_inst = sub.add_parser("install", help="install wrappers + hotkeys")
    p_inst.add_argument("--quiet", action="store_true")
    p_test = sub.add_parser("test", help="record N seconds and transcribe")
    p_test.add_argument("-s", "--seconds", type=int, default=4)
    p_diag = sub.add_parser("micdiag", help="record N seconds and diagnose the mic")
    p_diag.add_argument("-s", "--seconds", type=int, default=4)
    sub.add_parser("sync", help="push/pull history via your private GitHub gist")
    p_login = sub.add_parser("login", help="sign in with a GitHub token (gist scope)")
    p_login.add_argument("token", nargs="?", default="", help="token, or omit to use `gh auth token`")
    sub.add_parser("logout", help="forget the stored GitHub token")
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
    if args.cmd == "cancel":
        return cancel_recording(cfg, int(time.time() * 1000))
    if args.cmd == "learnwatch":
        return learnwatch(cfg)
    if args.cmd == "bg-polish":
        return cmd_bg_polish(cfg, args.ctx)
    if args.cmd == "learn":
        return cmd_learn(cfg)
    if args.cmd == "escwait":
        return escwait(cfg)
    if args.cmd == "altwatch":
        return altwatch(cfg)
    if args.cmd == "overlay":
        return run_overlay(cfg) or 0
    if args.cmd in ("history", "settings"):
        return run_main(cfg, "settings" if args.cmd == "settings" else "history") or 0
    if args.cmd == "install":
        install(cfg, quiet=getattr(args, "quiet", False))
        return 0
    if args.cmd == "test":
        return cmd_test(cfg, args.seconds)
    if args.cmd == "micdiag":
        return cmd_micdiag(cfg, args.seconds)
    if args.cmd == "sync":
        return sync_now(quiet=getattr(args, "quiet", False))[0]
    if args.cmd == "login":
        tok = (getattr(args, "token", "") or "").strip() or gh_token_from_cli()
        if not tok:
            print("no token: pass one, or run `gh auth login` first")
            return 2
        try:
            u = _gh("GET", "/user", tok)
        except Exception as e:
            print(f"sign-in failed: {e}")
            return 1
        creds_save(tok, u.get("login", ""))
        cfg.setdefault("sync", {})["enabled"] = True
        cfg["sync"]["auto"] = True
        save_config(cfg)
        print(f"signed in as @{u.get('login','?')}")
        return sync_now(quiet=False)[0]
    if args.cmd == "logout":
        creds_clear()
        cfg.setdefault("sync", {})["enabled"] = False
        cfg["sync"]["gist_id"] = ""
        save_config(cfg)
        print("signed out")
        return 0
    ap.print_help()
    return 1


if __name__ == "__main__":
    sys.exit(main())


