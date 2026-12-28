# SpeakType — Linux 全局语音输入

按下快捷键，说话，再按一次（或按 Esc），文字就出现在你正在打字的窗口里。
基于本地 [VoCoType](https://www.nextscene.cn/) 离线语音引擎的开源 BYOK 替代品
（对标 Typeless / Wispr Flow）。

![录音悬浮窗](docs/overlay.png)

- **随处听写** — 录音开始时记下真正持有键盘焦点的窗口（XGetInputFocus，而不是不可靠的 _NET_ACTIVE_WINDOW），结束后把焦点还给该窗口再发粘贴键；终端类应用自动用 Ctrl+Shift+V（WM_CLASS 由 Xlib 读取）。
- **想停就停，说错就撤** — 再按一次快捷键 = 结束并转写；**录音中按 Esc = 直接取消**（丢弃这段音频，不识别、不润色、不粘贴、不进历史）。Esc 靠被动 X11 抓键，只在录音期间生效、不抢焦点。停止绝不会反弹成新录音：切换有文件锁串行化、冷却期吞掉重复触发、上一段还在转写时不允许开始新录音。
- **看得见才安心** — 录音悬浮窗有红点计时、音量条、实时字幕；停止后显示「转写中 → 润色 3/6 → 已输入 214 字 / 噪音忽略 / 失败」。
- **AI 润色，自带钥匙（BYOK）** — 任何 OpenAI 兼容接口（DeepSeek、Groq、硅基流动、Ollama…）都能用来去口语词、补标点。长文本分段并行润色，失败的分段回退原文，绝不丢字。
- **不丢任何东西** — 识别结果先写历史再粘贴，粘贴失败也不会丢字；粘贴后剪贴板仍保留该文本，随时可以手动 Ctrl+V。
- **越用越准，但先确认再放行** — 粘贴后你手动改词、全选复制一下，我就把「错词 → 对词」记下来：单处小改直接生效，分散大改要第二次出现才生效；敏感内容（密码、卡号、token）一律不学；单字规则不会误伤；设置页可启用/停用/删除，还能看到每条命中了多少次；润色模型也会拿到你生效中的词表。
- **原录音可回溯** — 每次听写都留一份原始 WAV（默认保留最近 300 条），历史里每条右侧有个音频小图标，点一下就下载到「下载」文件夹；详情栏也有「原录音」按钮。设置里可关掉保留。
- **历史倒序 + 随手处理** — 最新一条在最上面；右上角「润色」可对当前这条再润一次（只改显示，不动原文），「复制」一键入剪贴板。
- **一个窗口** — 历史 + 设置合并为一个窗口两个标签页。

| 历史 | 设置 |
|---|---|
| ![历史](docs/history.png) | ![设置](docs/settings.png) |

## 环境要求

- Linux，X11（GNOME 已实测）
- Python 3.8+，**PyGObject**（`python3-gi` / GTK 3）和 **tkinter**（悬浮窗用，应用会自动挑选合适的解释器）
- `pipewire`（`pw-record`）、`xdotool`、`xclip`、`notify-send`
- 正在运行的 **VoCoType** 引擎（v5.0.9，unix-socket 模式）做离线识别

## 快速开始

```bash
git clone https://github.com/musofan/speaktype.git
cd speaktype
python3 speaktype.py install      # 安装 wrapper + GNOME 快捷键
python3 speaktype.py test -s 4    # 录 4 秒 → 转写 → 打印，健康检查
python3 speaktype.py micdiag      # 录 4 秒 → 报麦克风电平与状态（不转写）
```

默认快捷键（设置页可改，改完点「应用快捷键」）：

| 动作 | 默认 |
|---|---|
| 开始录音 | `F9`（支持裸修饰键如右 Alt，会用一个常驻被动抓键处理） |
| 结束录音 | 再按 `F9`，或 `Esc` |
| 历史 + 设置窗口 | `Super+F9`（备用：`Ctrl+Alt+H`） |
| 设置窗口 | `Ctrl+Alt+S` |

`install` 会自动解绑占用了这些键的旧绑定（比如老的 VoCoType 脚本）——同一个键挂两个处理，正是「按停止却又开始录音」的成因。

> Esc 只在录音期间被抓取，录音一结束就释放，其他软件里的 Esc 完全不受影响。

## 语音识别

双引擎，自动降级：

1. **Google AI Studio**（`gemini-helium` 或任何带 Audio 模态的模型）——配置后
   为主引擎。一次 `generateContent` 调用同时携带音频和转写提示词，转写+润色
   一步到位。请求默认走本机 Clash 代理（`http://127.0.0.1:7897`），可在
   `gemini.proxy` 覆盖。
2. **VoCoType**（本地 FunASR，Unix socket）——降级引擎。Gemini 未启用、
   无 API key、或出错（网络不通、限流、key 无效）时自动切换。离线可用。

配置方法：

```bash
export GEMINI_API_KEY=AIza…       # 不落盘
python3 speaktype.py test -s 4     # 日志应显示 "gemini: N chars in X.Xs"
```

或写入 `~/.config/speaktype/settings.json` 的 `gemini.api_key`。

`settings.json → gemini` 可调：`model`、`proxy`、`timeout`。

## BYOK：用自己的 LLM 润色

设置页 → **AI 润色（BYOK）**：选一个预设（DeepSeek、OpenAI、Groq、硅基流动、
Ollama…）或选 custom 填 Base URL + 模型。Key 存本机 `~/.config/speaktype/settings.json`
（绝不随仓库发布），或导出环境变量：

```bash
export SPEAKTYPE_API_KEY=sk-…      # 推荐：不落盘
```

设置页里的「测试 LLM 连通」会真实发一次请求，润色前先确认能用。

设置页里的「测试 LLM 连通」会真实发一次请求，润色前先确认能用。

### 润色策略：只整理，不改写

| 级别 | 做什么 |
|---|---|
| 轻度 | 删口头禅与重复、补标点。不动语序、不改句子 |
| 标准（默认） | 再加断句分段、修明显同音错字（「部属」→「部署」） |
| 深度 | 长内容按话题分段重组，每段首句优先用你的原话 |

每一级都有**幻觉护栏**：返回结果若比原文短 45% 以上（变成摘要）、长 60% 以上、
带「以下是/希望对你有帮助」这类对话腔、或引入了 25% 以上你没说过的字，直接丢弃，
退回本地清洗稿。**它不会把你说的话总结掉。**

即使关掉 LLM，本地清洗也会跑：删「嗯/呃/那个/就是说/你知道吧」、去结巴（我我我→我）、
删重复整句、补标点；看看/谢谢/刚刚/慢慢这类真词不会误删。

400 字以上可打开「附加要点」，正文末尾单独加 3-5 条要点（只从原文取，不推测）。

`settings.json → llm` 可调：`polish_level`、`gist`、`single_shot_chars`（900 字以内
单次请求，保住跨句结构）、`chunk_chars`、`timeout`（默认 30s，超时退回清洗稿）。

**低延迟策略（防止“转写特别慢”）。** 润色绝不无限期阻塞粘贴：

- `polish_deadline_ms`（默认 12000）：润色最多等这么多毫秒，到点就先粘贴本地清洗稿；
- `hedge_ms`（默认 3000）+ `fallback_model`（默认 `deepseek-flash`）：主模型沉默超过宽限期后，
  并行再发一个快模型，谁先返回用谁——主模型（如 gemini-helium）网关卡死也不会拖慢听写。
  选 `deepseek-flash` 是实测结果：227 字样本稳定 ~7s 出全量润色（纠错 RTL8153 + 分段 + 要点），
  而 sensenova-6.8-flash 同样本直接 30s 超时；
- 限期到了还没润完，`bg-polish` 子进程会在后台继续润色，完成后自动更新历史记录，
  并在剪贴板未被占用时把润色版放进剪贴板（通知「按 Ctrl+V 覆盖」），绝不改动你
  正在编辑的窗口；
- `min_chars`（默认 12）：太短的口令（“我知道了。”）直接跳过 LLM。

## 单文件，零依赖

全部功能 —— ASR 客户端、LLM 润色、粘贴引擎、悬浮窗、历史、设置、快捷键安装 ——
都在一个约 1600 行的 `speaktype.py` 里，标准库起步（GTK/tkinter 按窗口懒加载）：

```bash
python3 speaktype.py --help
# record | stop | overlay | history | settings | install | test | micdiag | version
```

## 配置

`~/.config/speaktype/settings.json`（首次运行自动生成；老版本
`~/.config/vocotype/config.json` 的 LLM 配置和历史会自动迁移）。

- **字号** — 设置页的 `− / +` 步进缩放所有窗口（75%–200%），立即生效。
- **语言** — 界面语言中文 / English，保存即切换。

## 已知怪癖（写清楚，不藏着）

- 某些 GNOME/mutter 会话根本不映射普通窗口；SpeakType 在 realize 时设置
  `override-redirect` 保证窗口一定显示。代价是面板收不到键盘焦点，删除/复制靠鼠标点。
- 某些发行版的 Tk 只暴露约 47 个 X 核字体（没有 Noto）。悬浮窗会探测
  `tkfont.families()` 并挑选第一个带中文的字体族（`song ti`、`Noto Sans CJK SC`…），中文永远不会变方块。
- 粘贴后剪贴板**故意**保留听写文本：还原旧剪贴板意味着手动 Ctrl+V 会贴出过期内容。

## 许可

MIT — 见 [LICENSE](LICENSE)。与 Typeless 及 VoCoType 无隶属关系；
VoCoType 是 NeXT-Scene 的产品。

改动记录与踩坑经验见 [CHANGELOG.md](CHANGELOG.md)。
