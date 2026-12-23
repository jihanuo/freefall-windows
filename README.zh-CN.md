# Freefall for Windows — 实时桌面智能体

[English](README.md) | [简体中文](README.zh-CN.md)

<p align="center">
  <img src="assets/windows/onboarding.png" alt="Freefall for Windows onboarding" width="300">
  &nbsp;&nbsp;
  <img src="assets/windows/home.png" alt="Freefall for Windows main window" width="300">
</p>

> 开源的 Windows Computer Use Agent 项目：Aivie 理解你正在使用的应用，读取内容并操作受支持的应用——说话或打字均可，支持任意模型（OpenAI、Anthropic、Gemini、OpenRouter、DeepSeek、本地 Ollama 或离线 Demo）。Freefall for Windows 目前是**源码预览**，不提供已签名安装包下载。

本项目基于开源项目 [walidboulanouar/freefall](https://github.com/walidboulanouar/freefall)（MIT）继续开发。Freefall for Windows 沿用上游 Freefall 名称以获得开源可见度，并保留上游 Rust 客户端核心、Windows 后端与安全设计。它在共享 Rust 客户端核心与真实 Windows 后端之上增加了原生 Windows 桌面应用（托盘 + WebView2 UI、按住说话、Live 语音、后台执行、确认卡片与覆盖层），同时包含共享的结构化 Computer Use 运行时与测试。

**两个品牌，同一产品类别。** Freefall for Windows 是开源项目；**Aivela** 是独立的长期品牌，**Aivie** 是助手名。两者都属于高级 Computer Use Agent。Freefall for Windows 与 OpenAI 及上游 Freefall 维护者无关联，也未获其赞助或背书。每项能力的证据与允许表述见 [docs/website-claims.md](docs/website-claims.md)。

- 许可证：MIT（见 [LICENSE](LICENSE)）
- 上游项目：<https://github.com/walidboulanouar/freefall>
- 本 Fork：<https://github.com/jihanuo/freefall-windows>
- 项目主页：<https://jihanuo.github.io/freefall-windows/>
- 网站能力声明与证据：[docs/website-claims.md](docs/website-claims.md)
- 贡献指南：[CONTRIBUTING.md](CONTRIBUTING.md)
- 上游原始 README：[README.upstream.md](README.upstream.md)
- English README：[README.md](README.md)

---

## 状态

本节与官网共享同一份状态表。

| 状态 | 内容 |
|---|---|
| 源码预览 | 应用、构建脚本与文档公开；尚未发布已签名的 Windows 安装包。本仓库不提供下载按钮。 |
| 共享运行时 | `src/freefall/computer_use/` 及定向测试已同步到本仓库（结构化 Computer Use 运行时 + 测试；2026-12-23 检出中 43 项测试通过）。`docs/v2` 中的真机结构化证据通过共享/Aivela 生产 hook 录制，并已如实标注。 |
| Freefall 桌面 UI | 托盘 + WebView2 工作台、确认卡片、点击穿透覆盖层，以及源码中的 V1.2 浮窗（图标、胶囊、快捷输入）。它是独立的 Windows 外壳，不是完整的 Aivela v2 氛围 UI（没有玻璃材质适配器，也没有 Aivela v2 的动作反馈模式/自动安静设置）。 |
| 待验证 | 真实模型中途改需求与暂停/恢复端到端、Freefall UI 接入结构化运行时、多显示器混合 DPI、外部读屏软件、实时专注助手/全屏、双品牌并发争用、Authenticode 签名与发布产物。 |

---

## 截图

界面采用清新的薄荷绿到天蓝色浅色设计（默认浅色，可一键切换深色），形态是 **Agent 助手工作台**：

- **Assistant 助手主页**：顶部状态与命令栏（输入框、按住说话、快捷键、发送、快捷指令）、模式与目标应用选择、当前任务进度卡片（时间线步骤）、醒目的 **Freefall says** 回答卡片、Live 语音卡片、紧凑的活动记录与底部披露/`brain verified`。
- **History 历史页**：可折叠的历史任务列表与状态徽标。
- **Settings 设置页**：应用内双栏设置页，含 Model & keys / Voice / Behavior 三个标签。

| 助手主页（干跑任务） | Onboarding（三步引导） |
|---|---|
| ![Home](assets/windows/home.png) | ![Onboarding](assets/windows/onboarding.png) |

| 历史记录 | 设置页 |
|---|---|
| ![History](assets/windows/history.png) | ![Settings](assets/windows/settings.png) |

| 确认卡片 | 深色主题 |
|---|---|
| ![Confirm](assets/windows/confirm.png) | ![Dark theme](assets/windows/dark.png) |

> 另有全屏透明覆盖层：`point`、`circle`、`arrow`、`highlight` 和 `ink.draw` 会在屏幕上绘制伙伴指针与标注（见下文）。源码中也包含 V1.2 浮窗（图标、胶囊、快捷输入）；完整的 Aivela v2 氛围玻璃 UI 尚未进入本仓库的桌面应用。

---

## 结构化理解（共享运行时）

Aivie 可以直接利用受支持应用提供的文本、控件和页面信息。在结构化信息足够的任务中，它不需要反复截屏来理解每一步。工作环境发生变化时，状态也随之更新。自绘控件、纯图像内容与未支持的应用仍可能需要截图，或暂时无法处理。

当前本仓库包含：

- `src/freefall/computer_use/` —— 共享的、无品牌结构化 Computer Use 运行时：冻结契约、桌面注册表与实体快照、带机器写租约的网关、读回校验与写前日志、Cua 驱动（`drivers/cua.py`）、受管 Playwright 浏览器适配器（`drivers/browser.py`）、刷新协调器与展示事件。
- `tests/test_computer_use_v2.py`、`tests/test_computer_use_r1_v2.py`、`tests/test_presentation_contract_v2.py`、`tests/test_browser_adapter_v2.py`、`tests/test_window_dirty_event.py` —— mock/单元测试覆盖（本次检出 43 项通过）。
- `docs/v2/` —— 验收矩阵、开发报告、驱动契约与共享运行时的真机证据。

本仓库**不**声称：

- Freefall 桌面应用不是完整的 Aivela v2 氛围 UI。Aivela 专属生产接线（`aivela.integration.*`，包括 task control、MCP 与 OpenCode 集成）位于 Aivela 仓库，不在本仓库。Freefall 桌面应用尚未端到端接入结构化运行时。
- `docs/v2` 中的真机运行使用 `aivela.exe` 与共享/Aivela 生产 hook 执行，属于共享运行时证据，而非 Freefall 桌面 UI 证据；引用前请先看 `docs/v2/r1-acceptance-matrix.md`、`docs/v2/v2-acceptance-matrix.md` 与 `docs/v2/ui-acceptance-matrix.md` 的状态标注。
- 共享/Aivela 运行时中的结构化模式为显式开启（`FREEFALL_COMPUTER_USE=structured`）。公开的 Freefall 桌面应用仍使用上游 client/session 路径，尚未接入该模式。

---

## 这个 Windows UI 版做了什么

上游的 Windows 预览版只有 `freefall-windows.exe` 终端客户端 + 一个只跑干跑（dry-run）的 `freefall.cmd` 启动脚本。本版本新增了独立的桌面应用 crate `clients/windows-app`（产物 `freefall.exe`），目前为源码预览，实现了：

| 能力 | 上游 Windows 预览版 | Freefall 桌面应用（源码预览） |
|---|---|---|
| 界面 | 终端命令行 | 原生托盘 + WebView2 桌面应用：窄图标栏、助手工作台、History 历史页、Settings 设置页、三步 Onboarding、浅色/深色主题 |
| 模型与密钥 | 环境变量 | 图形化选择 provider / model，密钥存 Windows Credential Manager（不落盘） |
| 语音输入 | 无客户端音频 | 全局按住说话（默认 `Ctrl+Alt+Space`）+ WASAPI 麦克风采集与流式音频帧 |
| 语音输出 | 无 | Live 模式 `voice_out` 播放 + SAPI 朗读 `say` 回复 |
| 确认交互 | 无 UI，一律拒绝 | 置顶倒计时确认卡片，用户点击才批准；超时自动拒绝 |
| 隐私同意 | 终端 Enter | 图形化同意弹窗，记录到 `~/.freefall/client-consent.json` |
| Drive 模式 | 被拒绝（缺少同意流程） | 显式同意弹窗后可用（真实鼠标键盘） |
| 屏幕绘制 | 无 | 透明点击穿透覆盖层：伙伴指针、圆圈、箭头、高亮、`ink.draw` |
| 系统集成 | 无 | 托盘菜单、单实例、开机自启、置顶、图标 |
| 目标应用 | `--private APP` 手工指定 | 应用下拉列表自动列出可见窗口 |
| 在目标应用内操作 | 支持 | 复用原有 UI Automation / SendInput / 低级钩子后端，完全保留 |
| 安全门 / 隐私模式 / 密码字段保护 | 支持 | 完全继承，未放宽任何限制 |

---

## 功能特性

### 桌面界面

- **Agent 助手式桌面布局（860×660，可调整大小，默认浅色薄荷绿→天蓝，可切换深色）**：无边框圆角窗口，自定义标题栏，左侧 68px 窄图标栏（Assistant / History / Settings 与主题切换），右侧居中内容画布。刻意做成助手工作台而非聊天窗口：没有聊天气泡和对话流。
- **V1.2 浮窗（源码）**：独立的无边框窗口，支持图标、胶囊、快捷输入面板三种形态（`ui/floating.html`、`ui/floating.css`、`ui/floating.js`、`floating.rs`、`interaction.rs`、`placement.rs`、`presentation_settings.rs`）。支持空闲可见性、记忆位置、主题、减少动态效果与屏幕反馈显示开关。这是 V1.2 外壳，不是完整的 Aivela v2 氛围玻璃 UI（玻璃材质适配器、反馈模式与自动安静设置属于 Aivela 侧）。
- **Assistant 助手主页**：顶部 hero 卡片含头像、当前状态、大号命令栏（输入框、按住说话麦克风、快捷键提示、发送按钮）、快捷建议 chips、模式分段控件（Dry-run / Background / Drive / Guide）、目标应用选择与模式说明。下方依次为当前任务卡片（标题、状态徽标、brain notes、带 ✓/✕/进行中 标记与错误信息的步骤时间线）、醒目的 **Freefall says** 回答卡片、Live 字幕卡片、紧凑的 Activity 活动记录（最近的请求、系统消息、错误与日志），底部为披露文本与 `brain verified` 徽标。
- **History 历史页**：以可折叠卡片展示历史任务及状态、notes，最新任务默认展开。
- **Settings 设置页**：应用内双栏设置界面，左侧 **Model & keys / Voice / Behavior** 标签：provider/model、Credential Manager 密钥保存与移除、语音识别（Off / OpenAI / Deepgram / Fake 测试）、语音语言、说话快捷键、开机自启、窗口置顶、Drive 总开关、语音朗读、Live 朗读、屏幕绘制等；一键保存，需要时自动重启 brain。
- **三步 Onboarding**：左侧渐变品牌面板 + 右侧表单卡片：
  1. 介绍（"An agent, not another chat"）；
  2. 选择模型（OpenRouter / OpenAI / Anthropic / Gemini / DeepSeek / Local Ollama / 离线 Demo），输入模型名与 API Key，密钥写入 Windows Credential Manager；
  3. 隐私披露与同意勾选，完成后进入主界面。
- **目标应用选择**：自动枚举当前可见顶层窗口（每进程合并、跳过 shell 窗口），支持“全屏”或仅共享某个应用（Private 模式）。
- **状态栏**：`Waiting for you` / `Listening…` / `Working…` / `Live` / 错误状态；页脚显示 `brain verified` 徽标（owner token 握手通过）。
- **浅色 / 深色主题**：图标栏一键切换清新浅色与深海军蓝深色主题，本地记住选择。
- **全部状态驱动**：Rust 维护单一状态源并整体快照推送给 WebView2，前端无框架、无打包器、离线可用。

### 语音：按住说话（Push-to-Talk）

- 默认全局快捷键 **Ctrl+Alt+Space**（可在设置中改为 `ctrl+shift+space`、`alt+shift+space`、`shift+f9` 等）。选择该默认值是因为 `Ctrl+Space` 在中文 Windows 上会切换输入法、`Ctrl+Shift` 切换键盘布局、`Alt+Space` 打开窗口菜单。
- 使用 `WH_KEYBOARD_LL` 低级键盘钩子，**绝不吞键**（始终 `CallNextHookEx`）。
- 按住时通过 cpal / WASAPI 采集默认麦克风，重采样为 **24kHz 单声道 PCM16**，按 20ms（480 采样）分块作为 `AudioIn` 二进制媒体帧流式发送；松开发送 `input.audio.end`，携带松开瞬间的鼠标指针位置（因此“点击”这类即时指令落在你指的位置）。
- 界面麦克风按钮同样支持按住说话。
- 麦克风不可用时按钮禁用并显示明确提示。

### Live 语音模式

- 点击 `Live` 按钮后持续采集麦克风、发送 `live.start`（可选朗读），接收并播放 brain 发回的 `voice_out` PCM16 24kHz 音频（cpal 输出，带重采样与队列上限），并显示 `live.state` / `live.transcript` / `live.activity` 字幕与状态。
- 再次点击或停止/按 Esc 两次会发送 `live.stop` 并静音。

### 语音朗读（TTS）

- `say` 回复通过 Windows 内置语音（SAPI `SpVoice`，COM 独立线程）异步朗读；开启“Speak replies aloud”时生效；Stop / Esc / 新请求会立即打断。
- 不依赖网络与密钥，行为对应 macOS App 的本地 `AVSpeechSynthesizer`。

### 模式与安全交互

- **Dry-run**：规划并展示每一步，不点击不输入（默认）。
- **Background**：只在目标应用内操作，不移动指针，需要先选择目标应用。
- **Drive**：使用真实鼠标键盘；首次启用弹出同意弹窗（说明影响），同意后才写入设置并允许 `session.create` 携带 `drive_consent: true`。
- **Guide**：只解释、指点、绘制，绝不执行。
- Demo 脚本模型会强制限制在 Dry-run / Guide。
- **确认卡片**：brain 的 `confirm.request` 会弹出置顶浮动卡片（480×176，倒计时、摘要、Cancel / Approve Now），同时主窗口显示兜底确认横幅；**只有用户显式点击才回复批准**，倒计时结束自动拒绝并关闭；确认不会自批准、不会被残留按键误触。
- **隐私同意**：首次使用某个托管服务（planner / safety check / STT）前弹出同意框列出接收方；接受集合持久化在 `~/.freefall/client-consent.json`（与上游 CLI 共用格式）。
- **Esc 两次停止一切**：复用上游低级键盘/鼠标钩子，会话线程轮询；停止会释放按住的键/鼠标、清空确认卡片并停止 Live/朗读；用户点击停止按钮发送与 Esc 等同的 `computer.input.nack(scope=escape)`。
- **密码字段保护、Private 模式失败关闭、屏幕捕获黄色边框、前端防误报**等均由上游核心与 Windows 后端保证。

### 屏幕覆盖层与绘制

- 独立全屏透明 WebView2 窗口（`WS_EX_LAYERED` 透明 + 鼠标穿透 + 不可聚焦 + 不进入任务栏），位置覆盖主显示器物理像素区域，并通过 `SetWindowDisplayAffinity(WDA_EXCLUDEFROMCAPTURE)` **排除在所有截屏之外**，不会污染发给模型的画面。
- 支持两类绘制来源：
  - brain 发送的 `ink.draw` 事件（`circle`、`rect`、`arrow`、`line`、`text`、`clear`）；
  - 非 `draw` 能力客户端收到的 v1 指令行：`point X Y "label"`、`circle X Y R`、`arrow X1 Y1 X2 Y2`、`highlight X Y W H`、`clear`。
- 帧像素坐标通过 core 提供的最新帧映射（`latest_mapping`：region + frame size）转换为屏幕物理像素，再按覆盖层 DPR 转成 CSS 像素绘制。
- 伙伴指针带脉动光晕与文字标签；所有图形支持 TTL 淡出、`clear` 立即清空；空闲时自动隐藏覆盖层窗口。

### 系统集成与 Brain 生命周期

- **托盘图标**：Shell_NotifyIcon 原生实现（无需额外依赖），左键显示窗口，右键菜单 Open / Stop / Quit；图标由项目 logo 生成（多尺寸 `.ico`）。
- **单实例**：命名互斥量 `Local\FreefallAppWindows`；二次启动向运行中的实例发消息唤起主窗口后退出。
- **开机自启**：`HKCU\Software\Microsoft\Windows\CurrentVersion\Run` 写入 `"freefall.exe" --minimized`。
- **Brain 管理**：应用启动时在后台线程启动自带的 Python brain：
  - 自动定位解释器：`FREEFALL_PYTHON` → 安装目录的 `brain\python\python.exe` → 从可执行文件/当前目录向上查找 `.venv\Scripts\python.exe`；
  - 端口选择：`8765` 被其他程序占用时自动尝试后续 10 个端口；
  - 使用全新 32 字节 owner token 启动 brain，并以 HMAC nonce 握手验证（`brain verified`）；owner 身份是 Drive 同意、确认与 Live 生效的前提；
  - 只向子进程注入 Credential Manager 中保存的、当前配置需要的 API Key（移除继承的 `*_API_KEY`），并写入 `FREEFALL_EXIT_WITH_APP=1`、`--only-named-hosted`、`--decider local`、`--app-provider`、`--stt` 等参数；
  - 退出时结束 brain 子进程；支持 `FREEFALL_BRAIN_URL` 连接外部 brain（用于开发/测试，会显示 `brain not verified`）。

---

## 快速开始

### 方式一：构建便携版（推荐本地试用）

前置条件：Windows 10/11 x64、WebView2 Runtime（Windows 11 自带；Win10 通常随 Edge 安装）、Rust 工具链（见下文开发一节）、Python 3.11+ 的 brain（仓库 `.venv` 即可）。

```powershell
# 在仓库根目录
powershell -ExecutionPolicy Bypass -File clients\windows-app\packaging\build-portable.ps1
```

生成 `clients\windows-app\packaging\out\Freefall-win-x64\`，包含：

```
freefall.exe            桌面应用（托盘 / WebView2 UI / 语音 / 覆盖层）
freefall-windows.exe    终端客户端（上游预览版）
WebView2Loader.dll      WebView2 加载器（必须与 freefall.exe 同目录）
freefall.ico            托盘与窗口图标
Run-Freefall.cmd        启动脚本
README.txt
```

双击 `Run-Freefall.cmd` 启动。开发环境该脚本会自动向上找到仓库的 `.venv\Scripts\python.exe`；否则请设置环境变量 `FREEFALL_PYTHON` 指向已安装 Freefall 的 Python，或设置 `FREEFALL_BRAIN_URL` 连接到已手动启动的 brain。

### 方式二：构建 MSI 安装包

MSI 会把桌面应用、终端客户端、Brain（python.org 官方签名的 embeddable Python + 哈希锁定的依赖）一起安装到 `Program Files\Freefall`，把 `bin\` 加入 PATH，并在开始菜单创建 **Freefall** 快捷方式（指向 `bin\freefall.exe`）。需要 PowerShell 7、.NET SDK（提供 WiX 5）、同小版本的 Python 宿主（3.13）以及网络：

```powershell
pwsh clients/windows/packaging/build-msi.ps1 -HostPython python
```

产物在 `clients/windows/packaging/out/Freefall-<version>-x64.msi`。CI（`.github/workflows/ci.yml` 的 `msi` job）会构建、静默安装、校验后卸载（`check-msi.ps1` 与 `scripts/ci/check_msi.py` 已同步更新以校验 `bin\freefall.exe`、`WebView2Loader.dll`、`freefall.ico` 及新的开始菜单目标）。

### 方式三：源码开发运行

```powershell
# 准备 brain（仓库根目录）
uv venv --python 3.12 .venv
uv pip install --python .venv\Scripts\python.exe -e ".[dev]"

# 运行桌面应用（debug 构建会显示控制台日志）
cargo run --manifest-path clients\Cargo.toml -p freefall-app

# 单元测试 / Lint
cargo test --manifest-path clients\Cargo.toml -p freefall-app
cargo clippy --locked --manifest-path clients\Cargo.toml -p freefall-app -p freefall-client-core -p freefall-protocol -p freefall-windows --all-targets -- -D warnings
```

首次打开会进入 Onboarding。没有 API Key 时可以选 **Demo**（`fake:demo`，离线脚本模型，无需网络和密钥）先体验完整流程。

---

## 使用说明

### 基础流程

1. Onboarding 选模型（或 Demo）→ 同意披露 → 进入主界面；
2. 在输入框输入请求（如 `scroll down`、`打开记事本并输入你好`）回车发送，或按住 `Ctrl+Alt+Space` 说话（需在设置中启用语音识别并配置相应 Key）；
3. 在 **Mode** 选择运行模式：Dry-run（默认）/ Background（先选目标应用）/ Drive（需先同意）/ Guide；
4. 任务过程显示在任务卡片中：计划步骤、每条指令结果、`say` 回答；
5. 有风险的动作会弹出置顶确认卡片；30/60 秒不回答视为拒绝；
6. 随时点击 **■ Stop** 或按两次 **Esc** 停止并释放所有按住的键；
7. 关闭主窗口最小化到托盘，托盘菜单可重新打开或退出。

### 环境变量（开发/测试）

| 变量 | 作用 |
|---|---|
| `FREEFALL_PYTHON` | 指定 brain 使用的 Python 解释器 |
| `FREEFALL_BRAIN_URL` | 连接已运行的 brain（如 `ws://127.0.0.1:8799/v1/session`），不启动新 brain |
| `FREEFALL_OVERLAY_CAPTURABLE` | 设置后覆盖层不排除出截屏（仅调试用） |

### 数据位置

| 内容 | 位置 |
|---|---|
| 非敏感设置 | `%APPDATA%\Freefall\settings.json` |
| API Key | Windows Credential Manager，目标名 `Freefall:<ENV_NAME>`（如 `Freefall:OPENAI_API_KEY`） |
| 托管服务同意记录 | `%USERPROFILE%\.freefall\client-consent.json` |
| 开机自启 | `HKCU\Software\Microsoft\Windows\CurrentVersion\Run` 的 `Freefall` 值 |

---

## 架构

```mermaid
flowchart LR
    subgraph UI["freefall.exe (Rust)"]
        W["WebView2 主窗口<br/>onboarding / 设置 / 任务 / 历史"]
        C["确认卡片窗口<br/>+ 倒计时"]
        O["透明覆盖层窗口<br/>伙伴指针 / 绘制"]
        T["托盘 + 单实例"]
        H["全局 PTT 钩子"]
        A["WASAPI 麦克风 / 语音播放 / SAPI TTS"]
        S["会话工作线程<br/>Client + Windows 后端"]
    end
    B["Python brain (serve)<br/>规划 / 安全门 / STT / Live"]
    M["模型提供商 / 本地模型"]
    W <-->|IPC + evaluate_script| UI
    W --> S
    C --> S
    S --> O
    H --> A --> S
    S <-->|回环 WebSocket + 媒体帧| B
    B <--> M
```

### 代码结构

```
clients/windows-app/              新增：Windows 桌面应用 crate（bin: freefall）
  src/main.rs                     UI 事件循环、窗口/WebView/托盘/热键/会话接线、IPC 处理、设置应用
  src/session.rs                  会话工作线程：core Client + Windows 后端、帧捕获节奏、确认、
                                  音频帧、绘制事件解析、应用列表
  src/audio.rs                    cpal WASAPI 麦克风采集与 voice_out 播放（线性重采样）
  src/hotkey.rs                   全局 PTT 低级键盘钩子（WH_KEYBOARD_LL）
  src/tray.rs                     托盘图标、菜单、隐藏消息窗口、单实例互斥量
  src/tts.rs                      SAPI SpVoice 语音朗读
  src/brain.rs                    brain 启动器（解释器定位、owner token、密钥注入、端口选择）
  src/settings.rs                 settings.json、provider 目录、Credential Manager、开机自启
  ui/index.html                   主界面（状态驱动，无框架）
  ui/confirm.html                 浮动确认卡片
  ui/overlay.html                 透明绘制覆盖层（Canvas）
  assets/freefall.ico 等          图标资源（由项目 logo 生成）
  build.rs                        复制 WebView2Loader.dll 到可执行文件旁
  packaging/build-portable.ps1    便携版打包
  README.md                       本 crate 的开发说明

clients/core/src/session.rs       扩展：ConfirmPolicy::Ask、answer_confirm、send_audio/end、
                                  live.start/stop、user_stop、voice_out 缓存、latest_mapping
clients/core/src/consent.rs       扩展：pending/accept（给 UI 用）
clients/core/src/lines.rs         扩展：接受 circle/arrow/highlight/clear 等 v1 绘制指令
clients/protocol/src/lib.rs       扩展：TaskUpdated notes/origin/routine、
                                  LiveState/LiveTranscript/LiveActivity/InkDraw 事件
clients/windows/                  上游 Windows 后端（截图 / UIA / SendInput / 钩子 / brain 命令）——直接复用
clients/windows/packaging/        MSI 脚本与校验（已同步加入桌面版）
scripts/ci/check_msi.py           更新 MSI 检查（桌面应用、WebView2Loader、图标、开始菜单目标）
tests/                            更新对应 Python 测试
```

桌面应用完全复用 `freefall-client-core` 的会话安全状态机（模式门、FrameGuard、InputArbiter、隐私裁剪、命令队列、结果上报）与 `freefall-windows` 的 Windows API 实现（`Windows.Graphics.Capture`、D3D11、WIC、UI Automation、SendInput、低级钩子），没有重写或放宽任何安全逻辑。

---

## 安全与隐私设计

- **默认干跑**：新会话默认 Dry-run；任何输入注入都必须经过模式门与安全门。
- **确认不可自批准**：`ConfirmPolicy::Ask` 只把 `confirm.request` 挂起并交给 UI；批准必须来自用户点击；超时或停止时客户端自动回绝；停止后到达的确认直接回绝。
- **Drive 需显式同意**：同意状态由设置与 UI 弹窗控制；`session.create` 只在用户同意后声明 `drive_consent: true`。
- **Private 模式失败关闭**：绑定目标进程（pid + 启动时间），无窗口则无帧，帧来源不符或进程退出/pid 复用即永久停止捕获。
- **密码字段永不读取**：UI Automation 缓存请求不包含密码字段值；元素表格与帧遮罩由上游隐私模块保证。
- **同意与披露**：启动后显示 brain 上报的托管服务接收方；首次遇到新接收方时弹窗征求同意，未同意不发送任何帧。
- **Owner token**：app 以一次性随机 token 启动 brain，通过 HMAC-SHA256 nonce 双向验证；token 不经过套接字、不写文件。
- **密钥只进子进程环境**：从 Credential Manager 读取，注入 brain 子进程环境变量；不写入配置文件/日志/WebSocket；清理继承的 `*_API_KEY`。
- **覆盖层不污染捕获**：覆盖层为 WebView2 透明背景、点击穿透、不可聚焦、不占任务栏，并通过 `SetWindowDisplayAffinity(WDA_EXCLUDEFROMCAPTURE)` 排除在屏幕捕获之外，不会进入发给模型的画面。
- **无遥测**：不新增任何网络上报。
- **Esc 两次**：会话线程在每次轮询与指令之间检查低级钩子事件；钩子线程异常退出按 Esc 两次处理（失败关闭）。

---

## 验证情况

- 共享结构化运行时（本次检出，2026-12-23）：`pytest tests/test_computer_use_v2.py tests/test_computer_use_r1_v2.py tests/test_presentation_contract_v2.py tests/test_browser_adapter_v2.py tests/test_window_dirty_event.py -o addopts="" -q` → **43 项通过**（mock/单元测试）。真机证据及其确切环境在 `docs/v2/`，来自共享/Aivela 生产 hook；逐条能力状态见 [docs/website-claims.md](docs/website-claims.md)。
- `cargo test --locked`（`freefall-app` / `freefall-client-core` / `freefall-protocol` / `freefall-windows`）：全部通过（app 7 个测试覆盖调度解析、设置/参数、音频重采样、PTT 钩子注入测试等）。
- `cargo clippy --locked ... --all-targets -- -D warnings`：通过。
- MSI 相关 Python 测试（`test_check_msi.py`、`test_msi_paths.py`、`test_msi_rustflags.py`、`test_windows_msi_installer.py`）：通过（其中 cmd.exe launcher 测试依赖本机交互环境）。
- 实机端到端验证（legacy 运行时；真实 brain + 模拟 brain）：Onboarding、设置保存/重启 brain、模式切换、Drive 同意、consent 弹窗、确认卡片批准与超时拒绝、Stop、Esc 两次、全局 PTT 热键与音频分块、overlay 透明绘制、单实例、退出时 brain 结束。
- release 便携版（`freefall.exe` + `WebView2Loader.dll` + 图标 + 运行时 DLL）实际启动验证 UI 渲染正常。

---

## 已知限制与后续计划

- **源码预览，无已签名安装包**：本地构建的 exe 首次运行会触发 SmartScreen 提示；MSI 也需要 Authenticode 证书，目前尚未发布已签名发布产物。
- **结构化运行时尚未接入 Freefall 桌面 UI**：共享包与测试已在本仓库，`docs/v2` 中的真机结构化运行通过 Aivela 生产 hook 完成。Freefall 桌面 UI 的端到端结构化任务尚未验证。
- **Freefall 桌面 UI 不是完整的 Aivela v2 氛围 UI**：没有玻璃材质适配器，也没有 Aivela v2 的动作反馈模式/自动安静/跟随标注设置；覆盖层支持 v1 绘制图形与轮廓标注。
- **MSI 需在带 WiX/.NET/PowerShell 7 的环境构建**：本仓库脚本与检查已更新，但本机缺少相应工具链未实际产出安装包。
- **Live 语音与云端 STT/模型** 需要真实 API Key 与麦克风，当前在无 key 环境仅验证了协议与音频通路。
- **覆盖层仅覆盖主显示器**；多显示器 / 混合 DPI 下其他屏幕的绘制待支持。
- **未声明完整 `draw` capability**：目前支持 v1 绘制指令与 `ink.draw` 事件；上游 `x-draw` 的 box/step/label/card/pen/marker/erase 等更丰富绘图语法尚待接入。
- **管理员窗口下 Esc 两次不可达**：Windows UIPI 限制（未提权进程收不到发往提权窗口的输入），上游文档已说明，需 UIAccess + 签名才能彻底解决。

---

## 参与贡献

欢迎贡献——见 [CONTRIBUTING.md](CONTRIBUTING.md) 与待处理的 [issues](https://github.com/jihanuo/freefall-windows/issues)。网站源码位于仓库的 `gh-pages` 分支；能力声明记录在 [docs/website-claims.md](docs/website-claims.md)。请勿在没有对应证据的情况下添加下载按钮或新的能力声明。独立品牌 Aivela 见 <https://github.com/jihanuo/aivela>。

## 致谢与许可证

- 上游项目：[walidboulanouar/freefall](https://github.com/walidboulanouar/freefall) —— brain、协议、Rust 客户端核心、Windows 后端与安全设计均来自上游。
- Freefall for Windows 与 OpenAI 及上游 Freefall 维护者无关联，也未获其赞助或背书。
- 本项目同样以 **MIT** 许可证发布，详见 [LICENSE](LICENSE)。
