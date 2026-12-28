# Changelog

All notable changes are documented here, newest first.

## [Unreleased] — Gemini speech-to-text

### 2026-12-28 — Google AI Studio ASR + polish

**背景**：VoCoType 本地 FunASR 是离线引擎，但用户想用 Gemini 做识别（音质好、
支持 93 种语言），并希望在一条链路上完成转写+润色。

**改动**：

1. 新增 `gemini` 配置段（`enabled`、`api_key`、`model`、`proxy`、`timeout`），
   默认 `enabled: false` — 不影响现有用户。
2. `_gemini_transcribe(cfg, wav)`：通过 Google AI Studio `generateContent`
   REST 端点发送 base64 WAV，一次调用完成转写。自动走 Clash 代理
   （`127.0.0.1:7897`），`[NO_SPEECH]` 视为有效空结果。
3. `_gemini_polish(cfg, text, with_gist)`：同一 key + 代理做润色，
   带词表（用户纠正过的 `wrong→right` 对）和保真护栏。
4. `transcribe_file` 先尝试 Gemini，失败/未配置/无 key 时自动回落到本地
   FunASR socket。`polish` 的单次请求路径同样优先 Gemini，失败走现有
   gateway fallback（`_polish_hedged`）。
5. 代理自动检测：`_proxy_opener()` 默认指向 Clash 混合口（`127.0.0.1:7897`），
   用户可通过 `gemini.proxy` 覆盖。

**验证**：8 项 mock 测试全过（disabled→None、no-key→None、success→文本、
NO_SPEECH→empty、HTTP 429→fallback、polish success、transcribe fallback、
transcribe gemini-primary）。`py_compile` 通过。

**待办**：用户需提供 Google AI Studio API key（`aistudio.google.com/apikey`），
设 `gemini.enabled: true` 后生效。

## [Unreleased] — mic-health diagnostics

### 2026-12-25 — "未检测到声音 未粘贴" 排查与完善

**症状（Symptom）**：F9 听写经常提示「没检测到声音，未粘贴」，且此前一直能用。

**根因（Root cause）**：不是软件回归——拒音守卫（`_reject_silence`）自词汇版
（`0c7ef07`）起就没改过，它在正确拦截一段确实接近静音的录音。真正的问题是
**麦克风信号塌了**：本机那支 USB 麦（`292b:f115`，单声道）在 12-25 18:40 起从
健康的峰值 13k–32k / voiced 46–80% 掉到峰值 400–1600 / voiced <1%（−37 dBFS 地板噪声）。
软件侧已全开：ALSA Capture `8191 [100%] [on]`、PipeWire source `vol 1.00` 未静音。
12-25 18:42 该设备被拔插重枚举也未能恢复。内置 ALC897 双声道信号强（peak 32767）
但 front/rear 麦克风孔 `available: no`（没插麦），采到的是开路噪声/直流漂移，
**不能**当兜底输入。

**改了什么（What changed）**：

1. 新增 `mic_health(wav)`：把被拒的片段分类为 `ok / dead / weak / noise`
   （dead=输入近零，weak=有信号但低于峰值阈值，noise=过峰值但几乎无 voiced 帧，
   即 AB13X 类 USB 麦的底噪死态）。
2. `_process` 的 SilentAudio 分支按分类给出**可操作**的提示：
   dead→「麦克风可能被静音或未接」；noise→「换麦克风或检查硬件」；
   weak→「靠近麦克风说话或调高输入增益」。
3. 新增 `micdiag` 子命令：录 N 秒 → 报电平（peak/rms/voiced）+ 健康分类 +
   列出全部 ALSA 采集设备 + 当前配置设备 + 建议。让「麦是不是死了」一目了然，
   不用再猜。
4. **顺手修一个真缺陷**：`polish_gist` 用了未定义的 `model`（`7c48f07` 引入），
   长文本分块路径下 `_maybe_gist` 会 `NameError` 并丢弃要点（日志
   `gist failed: NameError: name 'model' is not defined`）。已改为读配置，
   且要点请求走 `fallback_model`（小请求、延迟敏感，不该用会卡的思考模型）。

**验证（Verification）**：`mic_health` 对真实片段分类正确（12-24 健康→ok、
12-25 被拒→noise、current rec→noise）；`micdiag -s 3` 本机实测输出
`health: noise (peak=676 rms=23 voiced=0.671%)` 并列出 3 个采集设备；
`polish_gist` mock 验证 NameError 已修、发送模型 = `deepseek-flash`（fallback）；
`py_compile` 通过。

**经验教训（Lessons）**：

- **「未检测到声音」优先怀疑硬件，不要先改软件**：拒音守卫是防御性的，它在
  正确工作。先看电平（`micdiag` / `test`），峰值从几千掉到几百就是麦克风/线材/
  接口问题，不是代码。
- **USB 麦会「死态」**：某些低成本 USB 麦（AB13X 类）会周期性进入只给
  −37 dBFS 底噪的死态，拔插或换口偶尔能救回，但不可靠。备一支正常麦克风。
- **内置声卡不是天然兜底**：板上声卡的麦克风孔 `available: no` 表示没插麦，
  采到的只是开路噪声（zcr≈0 的直流漂移）。要用它当输入，得先插麦再开 profile。
- **小请求别用会卡的思考模型**：要点/摘要这种几百 token 的调用，延迟敏感，
  应该走快模型（`fallback_model`），而不是主模型（思考模型可能烧光预算或
  在网关上被排队）。
- **防御性守卫也会掩盖上游故障**：把「拒音分类」做出来，用户才不会在
  硬件坏了时反复撞同一堵墙。

---

## Released

### 2026-12-23 — "识别转写用时非常长" 排查与修复

**症状（Symptom）**：一次听写从按 F9 到文字进输入框要几十秒到三分钟。

**根因（Root cause）**：慢的不是识别。ASR 是本地引擎，实测 0.2–3.8s，正常。
真正的大头是**润色阶段**：主模型 `gemini-helium`（思考模型）在这台共享网关上
极不稳定，实测多次 45–180s 读超时（8s 内直接 `TimeoutError`，也有偶发 5.5s 成功）。
旧的润色逻辑是「主模型等完整个超时 → 重试 → 才退回清洗稿」，每次听写都要为
一个卡死的模型白等几十秒，且拿不到润色结果。

**改了什么（What changed）**：

1. `_polish_hedged()` 重写为循环式对冲：
   - 主模型先独享 `hedge_ms`（默认 3000）宽限期；到点没答 → 并行发 `fallback_model`，
     谁先返回可用正文就用谁；
   - 主模型**秒失败**（HTTP 错误而非沉默）→ 立即切 fallback（旧代码这里直接放弃润色，
     3 秒返回没润色的原句）；
   - fallback 被 429 限流 → 不抛弃仍在跑的主模型，继续等到 deadline；
   - 两个模型都失败才抛错，调用方回退到本地清洗稿。
2. `fallback_model` 由 `sensenova-6.8-flash` 换成 `deepseek-flash`。227 字样本实测：
   `deepseek-flash` ~7s 出完整润色（纠错 `二tl八幺五三→RTL8153`、分条、带「—— 要点」），
   而 `sensenova-6.8-flash` 同样本 30s 超时——这正是 200+ 字听写老是错过 12s 粘贴
   deadline、只能贴出未润色文本的原因。
3. 配套：`timeout` 60→30s、`retry` 2→1、`min_chars=12`（太短口令跳过 LLM）、
   `polish_deadline_ms=12000`（到点先粘贴清洗稿，润色交 `bg-polish` 后台补）、
   `_process` 在 deadline 内先粘贴、`bg-polish` 只在剪贴板仍持有清洗稿时升级。

**验证（Verification）**：6 个对冲 mock 场景全过（含主模型秒失败、fallback 429 两个
修复点）；端到端 227 字 → 8.1s（修复前同量级 45–180s），在 12s deadline 内，
纠错与要点都在；`speech_clean`/护栏离线回归正常；`py_compile` 通过。

**经验教训（Lessons）**：

- **先测再说**：别凭感觉猜“识别慢”。把 ASR、润色、粘贴分段计时，一眼看出大头在
  润色而非 ASR。
- **共享网关上“思考模型”不可靠**：`gemini-helium` 这种带 reasoning 的模型在共享
  网关会被排队/限流，表现为读超时或偶发快速成功，且 `reasoning_effort=none` 等
  关闭思考的参数无效。**永远不要只依赖一个慢模型**——主模型 + 快模型对冲，
  谁先回用谁。
- **对冲（hedged request）要覆盖失败模式，不只是超时**：主模型“沉默”和主模型
  “报错”是两种不同情况，前者用宽限计时，后者要立即切换；fallback 自己失败
  （429/5xx）时不能放弃仍在跑的主模型。只处理一种失败模式的“对冲”会在另一
  种下偷偷退回未润色文本。
- **fallback 也要实测**：同一个网关上的不同“快模型”差异巨大。227 字样本
  `deepseek-flash` 7s、`sensenova-6.8-flash` 30s 超时——选 fallback 前必须用
  真实长度的样本 A/B，不能只看短句。
- **粘贴永远不该被润色卡死**：给润色一个 deadline，到点先贴本地清洗稿，
  润色结果后台补、且只在用户没动手编辑时升级（绝不改用户正在编辑的窗口）。
- **超时/重试预算**：`timeout` 从 60→30、`retry` 2→1。重试叠加是慢的放大器，
  尤其在网关故障时“重试”等于把超时乘几倍。

### 已发布提交（Released commits）

- `001e0e3` docs: CHANGELOG with the slow-dictation root cause and lessons
- `aa210b6` Polish: robust hedge + deepseek-flash fallback
- `7c48f07` Polish: survive flaky gateways and thinking-model token budgets
  （`PolishTruncated` 检测、空正文加倍预算、`tidy_spacing`、max_tokens 预算）
- `893a30a` Polish: faithful editing strategy with a hallucination guard
  （三层策略：本地清洗 / 三档 prompt / 幻觉护栏）
- `e0d11ad` History: keep each recording and download it from the entry
- `2d734c6` Vocabulary v2: confidence-gated learning with safety guards
