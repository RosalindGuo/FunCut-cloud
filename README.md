# 剧赚赚 AI 剪辑工具（FunCut）

剧赚赚 AI 剪辑工作台，支持高光剧情混剪、短剧解说、卡点混剪和剧集智能拼接，
提供手机号登录、积分和订单管理、可选内容安全审核以及草稿恢复。核心架构为"剪辑脚本 JSON 驱动":分析阶段产出
一份带时间码的剪辑脚本,渲染层只按脚本执行,分析与执行完全解耦。

## 安装与体验(第一次拿到这个项目)

1. 解压后双击 **`setup.bat`**,等它自动装好环境(首次约 2-5 分钟,需联网)
2. 基于 `config.example.toml` 配置本机 `config.toml`，向项目负责人获取所需朱雀模型/工具密钥、OSS、短信和支付配置。正式密钥和支付证书通过服务器环境变量或受保护的本地文件提供。
3. 双击 **`start_clipflow.bat`**，浏览器会自动打开工作台。

体验须知:剧情混剪需要几分钟(字幕识别+AI 分析+渲染);成品时长为目标时长的
80%~115%(以完整场景为单位剪辑);"保留人声"走云端分离,较慢且计费。

## 开发者运行

```powershell
uv sync                                   # 安装依赖(首次约 1-2 分钟)
uv run uvicorn app.main:app --port 8000   # 启动
# 浏览器打开 http://localhost:8000
```

本地测试入口为 `start_funcut_local.bat`（127.0.0.1:8001）。默认使用本地验证码测试模式。公网实例使用正式短信服务。

配置在 `config.toml` 或环境变量。`job_workers` 控制同时执行的任务数，`FUNCUT_JOB_WORKERS` 可覆盖配置。

换电脑或重新部署后，先运行全局环境检查，避免在提交任务时才发现缺少配置：

```powershell
.venv\Scripts\python.exe tools\check_runtime_setup.py
```

该检查覆盖 FFmpeg、Python 依赖、BGM、字幕识别、剧情与解说 LLM、TTS、人声分离、
敏感内容检测，以及四个创作模式的提交条件；不会调用付费 API。

## 敏感内容检测配置

敏感内容检测采用“FFmpeg 抽帧联系表 + 朱雀多模态图片理解 + 高风险时间段自动移除”的流程。
启用前需要在 `config.toml` 或对应环境变量中配置：

- `[app] ffmpeg_path`：FFmpeg 可执行文件路径。
- `[zhuque] enabled/base_url/safety_task_code`：朱雀网关及支持图片输入的审核任务 Code。
- 服务端使用 `ZHUQUE_MODEL_API_KEY`、`ZHUQUE_TOOL_API_KEY` 配置当前环境的模型和工具密钥。请求头使用 `x-system-id: zhangshi`、`x-api-key` 及 `auth-id`（来自 `ZHUQUE_AUTH_ID`）。带 `code` 的任务提交使用模型密钥，`processAudio` 和不带 `code` 的 `queryTask` 使用工具密钥。
- `[aliyun_ims] access_key_id/access_key_secret/oss_bucket/region`：临时联系表上传所需 OSS 配置。

本地依赖检查（不调用任何外部 API）：

```powershell
.venv\Scripts\python.exe tools\check_safety_setup.py --local-only
```

朱雀任务和 OSS 配置完成后的全量检查：

```powershell
.venv\Scripts\python.exe tools\check_safety_setup.py
```

完整实测仍需提交一条开启“敏感内容检测”的任务，以验证朱雀任务能够接收多张 `images` URL
并返回约定的 JSON 结构。审核过程中上传的 OSS 临时图片会在请求结束后自动清理。

> ⚠️ 本机(无独显)必须使用 libx264 软件编码,已在代码中写死。
> 不要改用 h264_qsv —— Intel 核显驱动会挂起(LiveKernelEvent 141)导致进程崩溃。

## 架构

```
上传素材 ─▶ probe 探测 ─▶ audio_prep 音频提取 ─▶ highlights 高光识别
        ─▶ beats 节拍检测 ─▶ subtitles 字幕识别(可选) ─▶ script 卡点脚本 ─▶ render 渲染
```

- **任务编排**: `app/orchestrator.py`,worker 线程逐阶段执行,任一阶段失败即终止并落盘错误
- **任务存储**: `storage/jobs/{id}/`(input / work / output + job.json)。用户、会话、任务归属、积分和订单使用 SQLite。
- **中枢数据结构**: `work/script.json` 剪辑脚本 —— 渲染只认这份 JSON;
  segments 已预留 `ost` / `narration_text` 字段,v1.1 的 LLM 解说稿直接填入同一结构
- **前端**: `static/` 纯 HTML+JS(SSE 实时进度),后续可平滑替换为 Vue 3

## 验证

在配置好 FFmpeg/FFprobe 的开发环境中运行 `pytest tests`，前端回归测试使用 `node tests/<文件名>.cjs`。自动化测试使用模拟接口和测试数据。
