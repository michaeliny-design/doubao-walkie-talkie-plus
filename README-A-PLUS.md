# Plan A+：级联后端（火山 ASR → DeepSeek → 豆包 TTS 2.0）

doubao-walkie-talkie 的**零覆盖增量改造包**。原「豆包端到端 O2.0」方案完整保留，通过一个环境变量在两套后端之间随时切换：

```
RADIO_CLOUD_BACKEND=e2e      ← 默认，原方案，行为与上游完全一致
RADIO_CLOUD_BACKEND=cascade  ← Plan A+，级联三段式
```

---

## 1. 架构

```
AIOC 采集 48kHz ──VAD 分段──▶ 上行重采样 16kHz PCM
                                    │
              ┌─────────────────────▼──────────────────────┐
              │ ① 火山 大模型流式语音识别 (sauc v3)          │  100ms 合包上行
              │    wss://…/api/v3/sauc/bigmodel_async      │  负包判停 → 全量转写
              └─────────────────────┬──────────────────────┘
                                    │ user_text
              ┌─────────────────────▼──────────────────────┐
              │ ② DeepSeek Chat（OpenAI 兼容 HTTP）          │  多轮历史 · max_tokens 200
              │    https://api.deepseek.com/chat/completions│  人设沿用原 system_role
              └─────────────────────┬──────────────────────┘
                                    │ assistant_text（按句分片）
              ┌─────────────────────▼──────────────────────┐
              │ ③ 豆包 大模型语音合成 2.0（V3 双向流式 TTS） │  24kHz PCM 流式返回
              │    wss://…/api/v3/tts/bidirection           │  事件 352=音频 351=句末
              └─────────────────────┬──────────────────────┘
                                    ▼
              回复整形 → AIOC PTT 发射（engine 原逻辑不变）
```

改动仅限「云端适配层」。采集、VAD 分段、重采样、轮次状态机、发射隔离、日志全部复用原代码。

## 2. 文件清单与合并方法

| 文件 | 性质 | 说明 |
|---|---|---|
| `radio-agent/src/radio_agent/cloud_cascade.py` | **新增** | 级联客户端 `CascadeClient`，与 `cloud.RealtimeClient` 同接口契约 |
| `radio-agent/src/radio_agent/router.py` | **新增** | 语音切换路由 `RouterClient`，包住两个后端，说命令即可换模型 |
| `radio-agent/src/radio_agent/backend.py` | **新增** | 后端工厂，读 `RADIO_CLOUD_BACKEND` / `RADIO_VOICE_SWITCH` 选择客户端 |
| `radio-agent/tests/test_cascade.py` | **新增** | 9 个离线单测（协议字节向量 + 本地 mock 三段全链路） |
| `radio-agent/tests/test_router.py` | **新增** | 10 个离线单测（命令匹配 + 路由切换 + 拦截确认全链路） |
| `tools/verify_backend.py` | **新增** | 后端选择冒烟检查 |
| `cli.patch` | 补丁 | `cli.py` 仅 2 行改动 |
| `env.additions.txt` | 配置块 | 追加到 `radio-agent/.env` |
| `radio-agent/src/radio_agent/protocol.py`、`__init__.py` | 与原项目相同 | 仅为本地跑测试附带，合并时与原文件相同，不会改变上游行为 |

**合并三步**（在原仓库根目录）：

```bash
# 1. 复制新增文件（不会覆盖任何上游文件）
cp -r doubao-walkie-talkie-a-plus/radio-agent/src/radio_agent/{cloud_cascade.py,backend.py} radio-agent/src/radio_agent/
cp doubao-walkie-talkie-a-plus/radio-agent/tests/test_cascade.py radio-agent/tests/

# 2. 应用 2 行补丁（也可手改，见下）
git apply doubao-walkie-talkie-a-plus/cli.patch

# 3. 追加配置
cat doubao-walkie-talkie-a-plus/env.additions.txt >> radio-agent/.env
```

`cli.patch` 的全部内容（手动改等价）：

```diff
--- a/radio-agent/src/radio_agent/cli.py
+++ b/radio-agent/src/radio_agent/cli.py
@@ -9,6 +9,7 @@
 from .settings import Settings
+from .backend import make_client
 from .journal import Journal
@@ -21,7 +22,7 @@
-    engine = Engine(settings, journal)
+    engine = Engine(settings, journal, client=make_client(settings, journal, args.env_file))
```

## 3. 服务开通与配置

`.env` 需要的凭证（追加块里已注释）：

| 用途 | 凭证 | 说明 |
|---|---|---|
| ① ASR + ③ TTS | 复用现有 `VOLC_API_KEY` 或 `VOLC_APP_ID` + `VOLC_ACCESS_KEY` | 同一火山语音控制台；需在控制台分别开通「大模型流式语音识别」与「语音合成 2.0」 |
| ② LLM | `DEEPSEEK_API_KEY` | https://platform.deepseek.com 申请 |

两处**默认值已按官方文档/价格选好**，一般不用改：

- ASR 资源 ID `volc.seedasr.sauc.duration`（识别 2.0，1 元/小时；1.0 是 4.5 元/小时）
- TTS 资源 ID `seed-tts-2.0`、音色 `zh_male_m191_uranus_bigtts`（云舟 2.0）
  **注意**：原 O2.0 的 `zh_male_yunzhou_jupiter_bigtts` 属端到端实时语音音色，**不在 TTS 2.0 音色列表中**，已默认换成官方 TTS 2.0 列表内的「云舟 2.0」；全部可选音色见 https://www.volcengine.com/docs/6561/1257544

## 4. 费用与延迟（典型一轮：10 秒提问 + 约 40 字回复）

| 项 | e2e（原方案） | cascade（Plan A+） |
|---|---|---|
| ASR | 含在端到端价内 | 1 元/小时 → 10 秒 ≈ **0.0028 元** |
| LLM | 同上 | DeepSeek-V3.2 ≈ **0.0013 元** |
| TTS | 同上 | 3 元/万字符 → 40 字 ≈ **0.012 元** |
| **合计** | **≈ 0.085 元** | **≈ 0.016 元（约 1/5）** |
| 松开 PTT 后等待 | 完整回复一次返回（约 1~2 秒） | 三段串行，约 **+1~2 秒**（自建级联典型 1.5~2.5 秒） |
| 回答质量 | 端到端模型内嵌文本能力 | DeepSeek-V3.2，复杂问答更强 |

对讲机场景「说完等回话」，+1~2 秒延迟可接受；若想继续压延迟，见 §7。

## 5. 实测检查清单（按序执行，Linux 上）

```bash
# ① 离线单测（无需密钥；9 个用例：sauc/TTS 帧字节向量、负包、切句、三段 mock 全链路、错误传播）
cd radio-agent && PYTHONPATH=src python tests/test_cascade.py -v

# ② 双后端冒烟（默认必须仍是 e2e；cascade 缺 DEEPSEEK_API_KEY 必须快速报错）
PYTHONPATH=src python ../tools/verify_backend.py src

# ③ 级联通路试通（无需 AIOC、不发射）：RADIO_CLOUD_BACKEND=cascade python -m radio_agent.cli replay 某段录音.wav
#    检查 data/最新run/turn 目录：user_text（ASR）、assistant_text（DeepSeek）、reply.wav（TTS 音频）

# ④ 上电台（需要 AIOC）：RADIO_CLOUD_BACKEND=cascade radio-agent run --once
```

## 6. 协议实测注意项（官方文档模糊处已做容错）

| 风险点 | 处理方式 |
|---|---|
| TTS 旧/新控制台鉴权头拼写不一致（`X-Api-App-Id` vs `X-Api-App-Key`） | 两个头都发（值相同），`X-Api-Key` 优先 |
| TTS 352 音频帧的 serialization 位文档自相矛盾（示例标 JSON 位） | `tts_decode` 带原始字节回退解析，两种帧都收 |
| ASR 4 字节帧无事件号，结束 = 最后一包「负包」（flags 0b0010） | `finish_input` 发空负载负包；若服务端报 45000002（空音频），把上一包 640 字节重复附加到负包再试 |
| sauc 建议单包 100~200 ms，而 engine 每 20 ms 一包 | `CascadeClient` 自动把 20 ms 包合成 100 ms 包上行（`VOLC_ASR_SEND_INTERVAL`） |
| TTS `StartSession` 的 `req_params` 字段名以官方 demo 为准 | 已按文档字段名（`speaker`/`audio_params`）组装；若报 45000001，对照官方 `tts_python.zip` demo 微调 `_synthesize` 的 payload |
| 火山 TTS PCM 未标明位深 | 按 24kHz s16le mono 处理（与端到端 API 及 `prepare_transmission` 的 `'<i2'` 解析一致） |

错误定位：两个云服务的握手响应头都有 `X-Tt-Logid`，已写入 journal（`asr_connected`/`tts_connected` 事件），排障时可直接交给火山。

## 7. 后续优化空间（不影响当前可用性）

- **延迟**：LLM 改流式（`stream: true`）+ TTS 按 `TaskRequest` 边收边发（官方推荐 LLM 直连 TTS 的分片方式），可把三段串行改为重叠流水，预计再省 1 秒左右。
- **回退**：把 `sauc_audio_request` 的负包换成带 sequence 的形式（flags 0b0011）对照官方 demo。
- **音色**：TTS 2.0 支持 `emotion`/`loudness_rate`/克隆音色（`seed-icl-2.0`），按需在 `VOLC_TTS_*` 扩展。

## 8. 语音切换模型（默认开启）

对着对讲机说一句话就能换模型，无需改配置重启：

- 当前是豆包 O2.0，说「**小台，切换到 DeepSeek**」→ O2.0 自然应答本轮，下一轮起改用 DeepSeek 回答
- 当前是 DeepSeek 级联，说「**换回豆包**」→ 级联链路直接拦截：跳过 LLM，用 TTS 播报固定确认「好的，已切换回豆包。」，下一轮起回到 O2.0（还省一次推理费）

实现方式：`router.RouterClient` 与两个后端同接口契约，engine 零感知；`RADIO_VOICE_SWITCH=1` 默认开启（工厂自动包一层，`.env` 里两项配置都没有时行为与原方案完全一致）。命令匹配对 ASR 转写文本去标点/空格/大小写后做包含匹配，短语表可用 `RADIO_SWITCH_TO_CASCADE` / `RADIO_SWITCH_TO_E2E` 自定义（逗号分隔，设置后替换默认表）。

语义边界：

- **切换按轮次生效**：切换命令所在轮由原模型答完，下一轮才换
- **两个后端并行保活**，各自的对话上下文（e2e 的 dialog_id / cascade 的文本历史）在切换往返中互不丢失；闲置重置（默认 5 分钟）或出错恢复会同时清空两边
- **缺凭证时安全拒绝**：未填 `DEEPSEEK_API_KEY` 时说切换命令不会切过去，journal 记录 `switch_rejected`；e2e 模式下模型的口头应答不受路由控制（提示词在上游 cloud.py 内固化），切换是否实际发生以 `backend_switched` 事件为准
- **误触发**：正常聊天提到「DeepSeek」也会切换。建议把命令表改成带唤醒词的形式，例如 `RADIO_SWITCH_TO_CASCADE=小台切换到deepseek`
- 关闭语音切换：`RADIO_VOICE_SWITCH=0`，回到按 `RADIO_CLOUD_BACKEND` 直连单一后端

切换事件都会写入 journal（`voice_command` / `backend_switched` / `switch_rejected` / `backend_router_ready`），排障时按事件名过滤即可。

## 9. 回滚

级联不满足预期时，删除 3 个新增模块与 2 个测试、还原 `cli.py` 2 行即可完全回到原方案：

```bash
rm radio-agent/src/radio_agent/cloud_cascade.py radio-agent/src/radio_agent/backend.py radio-agent/src/radio_agent/router.py
rm radio-agent/tests/test_cascade.py radio-agent/tests/test_router.py
git checkout radio-agent/src/radio_agent/cli.py   # 或手动还原那 2 行
```

或者不动文件、只把 `.env` 里 `RADIO_CLOUD_BACKEND` 设回 `e2e`（或删除该行）、`RADIO_VOICE_SWITCH=0`——工厂直接走原 `RealtimeClient`，级联与路由代码不参与任何执行路径。

---

**协议与计费依据**：大模型流式语音识别 https://www.volcengine.com/docs/6561/1354869 ·大模型语音合成 V3 双向流式 https://www.volcengine.com/docs/6561/1329505 ·TTS 音色列表 https://www.volcengine.com/docs/6561/1257544 ·计费说明 https://www.volcengine.com/docs/6561/1359370 ·DeepSeek API https://api-docs.deepseek.com/zh-cn/
