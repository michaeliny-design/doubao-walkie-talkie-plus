# 豆包对讲机语音助手

通过 AIOC 开发板，把普通对讲机连接到电脑和云端大模型。在另一台对讲机上按住发射键说话，松开后等待 AI 通过无线频道回复。

项目提供独立硬件命令行工具、无界面语音服务和轻量 Web 中台，方便后续接入桌面应用。

## 当前状态

- 已实现 AIOC 收音、音频发射、PTT 控制和设备检查，Windows 与 macOS 均已实机验证。
- 双后端：豆包端到端实时语音模型（E2E），以及 DeepSeek 级联后端（火山 ASR → DeepSeek → 豆包 TTS 流式播报），支持新版 API Key。
- 已完成真实语音往返测试，接收端确认回复清晰、完整。
- 支持唤醒词门控与连续追问、模型语音口令切换、连续多轮上下文，保存双方文字、收发录音和运行日志。
- 发射音频已做窄带整形：300–3400 Hz 带通、噪声门、PTT 前导静音和发射增益。
- Web 中台（`radio-agent web`）：实时状态、对话记录与录音回放、人设/音色预设、发射参数与播报时长热改、远程启停重启。
- **仍需注意：射频干扰下可能出现发射时 USB 掉线、PTT 持续占用。** 调整天线方向、远离天线走线和加磁环有明显帮助，根因尚未完全确认。
- 本仓库是上游 [ottomao/doubao-walkie-talkie](https://github.com/ottomao/doubao-walkie-talkie) 的延续开发版，代码同步在 Gitee（hang2lin/doubao-walkie-talkie-plus）与 GitHub 镜像（michaeliny-design/doubao-walkie-talkie-plus），新增功能见下节。

## 工作方式

```text
手持对讲机 → 无线频道 → 对讲机 + AIOC → 电脑（可选 Web 中台查看）→ 云端模型
手持对讲机 ← 无线频道 ← 对讲机 + AIOC ← 电脑 ← 模型回复
```

本地检测人声并流式上传，连续静音约 1 秒后结束本轮。识别文本需通过唤醒词门控（默认“豆包豆包”，`RADIO_WAKE_REQUIRED`）才触发回复；回复发出后 30 秒追问窗口内（`RADIO_FOLLOW_UP_SECONDS`）无需唤醒词即可连续对话。收到完整回复后才发射，响应速度受网络、模型和回复长度影响。

这是半双工应用：等待回复和发射期间不接纳、录制新的问题。频道按人与 AI 对话设计，不区分说话人。同一次运行保留上下文，默认空闲 5 分钟后重置；重启不会自动加载历史对话。

## 相对上游的新增功能

- **Windows 适配与长期部署**：文件锁、信号和音频设备在 Windows 上完整跑通，可在办公/书房等机器上长期后台运行。
- **唤醒词 + 连续追问**：避免频道闲聊误触发；追问窗口内免唤醒。
- **DeepSeek 级联后端**：火山 ASR → DeepSeek（流式生成，注入本地日期）→ 按句流式 TTS，首句文本一到即开始合成播报；对着对讲机说“切换到 deepseek / 切换回豆包”即可热切换后端（`RADIO_CLOUD_BACKEND`、`RADIO_VOICE_SWITCH`），也可从 Web 中台重启切换。
- **发射音频调优**：`RADIO_TX_GAIN` 增益、300–3400 Hz 双级带通（`RADIO_TX_HIGHPASS_HZ` / `RADIO_TX_LOWPASS_HZ`）、包络噪声门（`RADIO_TX_NOISE_GATE_DBFS`，默认 -42 dBFS）、PTT 后讲话前静音（`RADIO_TX_LEAD_IN_SECONDS`，默认 0.4 秒，给对端静噪打开时间，避免句首丢字）。
- **Web 中台**：`radio-agent web --host 0.0.0.0 --port 8765` 启动后，局域网/Tailscale 的手机和电脑浏览器都能看：实时状态（SSE）、按轮次查看对话与在线播放收/发录音、过滤空转写等无效轮次、搜索文本；「人设与音色预设」一键切换默认助手/儿童故事机/英语陪练/硬核百科（音色 `VOLC_SPEAKER`、系统人设 `RADIO_SYSTEM_ROLE`、播报上限 `RADIO_MAX_REPLY_SECONDS`，对两种后端都生效）；发射参数面板可热改并一键重启；启停/重启 `radio-agent run`。中台只读写白名单参数，不返回任何 API 密钥。Windows 上需放行 TCP 8765，并注意删除可能自动生成的 `python.exe` 入站 Block 防火墙规则（会拦住 8765）。

## 准备条件

- 一台 Windows 10/11 或 macOS 电脑和 Python 3.11 或更高版本（Windows 实机验证为 Python 3.13.2）。
- AIOC、支持数据传输的 USB 线、接口兼容的对讲机。
- 另一台配置为相同可用频道的对讲机，用于通话测试。
- 火山引擎语音服务凭证，并开通对应的实时语音服务；使用 DeepSeek 级联后端时另需 DeepSeek API Key。
- 允许应用使用麦克风。

项目控制音频和发射键，不提供频道、频率、功率读写；请先在对讲机上完成配置。

## 快速开始

### 安装

```sh
git clone https://gitee.com/hang2lin/doubao-walkie-talkie-plus.git
# GitHub 镜像：git clone https://github.com/michaeliny-design/doubao-walkie-talkie-plus.git
cd doubao-walkie-talkie-plus
python3 -m venv radio-agent/.venv
radio-agent/.venv/bin/pip install -r radio-agent/requirements.lock -e ./cli -e ./radio-agent
```

Windows（PowerShell，仓库根目录）：

```powershell
python -m venv radio-agent\.venv
radio-agent\.venv\Scripts\pip install -r radio-agent\requirements.lock -e .\cli -e .\radio-agent
# 网络慢时可用国内镜像：pip install -i https://pypi.tuna.tsinghua.edu.cn/simple ...
```

两个模块安装在同一虚拟环境中。后续命令均在仓库根目录执行；Windows 下把 `radio-agent/.venv/bin/` 换成 `radio-agent\.venv\Scripts\` 即可。

### 配置密钥

```sh
cp radio-agent/.env.example radio-agent/.env
chmod 600 radio-agent/.env
```

Windows：`Copy-Item radio-agent\.env.example radio-agent\.env`。

编辑 `radio-agent/.env`，填写自己的 `VOLC_API_KEY`。新版语音控制台 API Key 已验证可单独鉴权，不需要 App ID。真实密钥不要写入示例文件或源代码；环境变量优先于配置文件。

默认后端（`RADIO_CLOUD_BACKEND=e2e`）使用豆包端到端实时语音模型 O2.0，模型参数 `1.2.1.1`，采用二进制实时语音接口，不能直接替换为 Seeduplex 3.0 的全双工 JSON 接口。DeepSeek 级联后端需另填 `DEEPSEEK_API_KEY` 等参数。旧版鉴权和完整参数见 [语音助手说明](radio-agent/README.md)。

### 检查与运行

```sh
radio-agent/.venv/bin/aioc devices
radio-agent/.venv/bin/aioc config
radio-agent/.venv/bin/radio-agent doctor

# 仅验证本地收音和语音分段，不访问模型、不发射
radio-agent/.venv/bin/radio-agent listen --seconds 10

# 持续运行
radio-agent/.venv/bin/radio-agent run

# Web 中台（可选，独立进程，与 run 同时运行，默认 http://<本机IP>:8765）
radio-agent/.venv/bin/radio-agent web --host 0.0.0.0 --port 8765
```

只连接一块 AIOC，并启用串口 PTT、关闭 AutoPTT。不符合要求时，可运行 `radio-agent/.venv/bin/aioc config --serial-ptt` 临时调整；不写入 Flash，重新上电可能需要再次执行。

看到 `listening` 事件后，在另一台对讲机上先说唤醒词（如“豆包豆包”）再说问题，松开发射键后等待回复。回复结束后的追问窗口内可直接继续说。按 `Ctrl+C` 停止；`run --once` 只运行一轮，`run --seconds 60` 限时运行。终端输出采用 JSONL，便于其他程序读取。Web 中台可独立后台运行，关闭浏览器不影响 `run` 进程。

## 日志与密钥保护

默认在 `radio-agent/data/` 按运行和轮次保存双方文字、状态、耗时，以及原始收音、上传音频、模型回复和准备发射的音频，Web 中台直接读取这些记录展示。检测到的语音会发送到云端模型服务；本地日志和录音可能包含私人信息，不随仓库发布，也不会自动清理。Web 中台接口只返回运行状态、对话文本、录音和白名单 TX/人设参数，不返回 API 密钥；局域网部署时请注意中台本身无登录鉴权，不要暴露到不可信网络。

`.gitignore` 排除了 `.env`、虚拟环境、录音、默认日志目录和固件二进制。只提交空白凭证模板 `.env.example`。修改日志目录时也要更新忽略规则。提交前检查暂存区，不要强行加入这些文件。密钥如曾公开，应立即更换，删除文件不能撤销泄露。

## 已知问题

### 发射断续

测试设备升级到官方 AIOC v1.4.1 后，macOS 播放时序和实际音质恢复正常。详见 [固件说明](hardware/firmware/README.md)。默认增益为 `0.75`，具体设备仍需实测调整。

### USB 掉线与持续发射

已观察到发射开始后，串口和音频接口一起消失。设备离线时软件无法保证释放 PTT。若持续发射，先关闭连接 AIOC 的对讲机电源，或断开对讲机侧连接。恢复连接后重新启动程序。设备在线时可尝试：

```sh
radio-agent/.venv/bin/aioc --json release
```

先使用低功率，确认插头牢固，让 USB 线远离天线，再逐项检查线材和抗干扰措施。Windows 实机经验：调整对讲机天线方向对底噪影响很大，USB 线和音频线加磁环、给对讲机加一条垂地线（counterpoise）也能改善掉线与卡 PTT。[AIOC 官方排障说明](https://github.com/skuep/AIOC/wiki/Troubleshooting) 记录了射频干扰导致掉线的类似现象，但本项目的根因尚未确认。

程序包含连接变化检测、发射超时和失败后的释放尝试，不保证热插拔自动恢复，也无法兜底硬件断连、进程强制终止或系统故障。

## 项目结构与测试

| 目录 | 用途 |
|---|---|
| [cli/](cli/README.md) | 独立 AIOC 控制包和命令行工具 |
| [radio-agent/](radio-agent/README.md) | 语音检测、双后端模型连接、会话调度、日志与 Web 中台（`web.py`） |
| [hardware/firmware/](hardware/firmware/README.md) | 固件诊断说明，不分发固件文件 |

```sh
radio-agent/.venv/bin/python -m unittest discover -s cli/tests -v
radio-agent/.venv/bin/python -m unittest discover -s radio-agent/tests -v
```

Windows 下把 `.venv/bin/python` 换成 `.venv\Scripts\python`。`radio-agent/tests` 包含核心轮次、级联后端和 Web 中台（`test_web.py`）的测试。

测试使用模拟硬件和本地 WebSocket，不会实际发射，也不需要云端密钥。硬件稳定性和实际收听效果仍需实机验收。

## 开源协议

本仓库自有代码采用 [MIT 许可证](LICENSE)。AIOC 硬件、固件和第三方依赖遵循各自的许可证；火山引擎服务遵循其服务条款。
