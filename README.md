# FunCut

FunCut 是面向海外短剧二创场景的 AI 智能剪辑工作台，提供从素材上传、内容理解、剪辑编排到视频渲染的一站式处理流程。

当前版本：`v1.3.0` 内测版。

## 核心功能

### 高光剧情混剪

- 识别多集素材字幕并理解剧情。
- 筛选冲突、反转、高光片段和结尾钩子。
- 保护对白边界，按目标时长生成连贯成片。
- 可选人声分离、BGM、发布安全检测和去重处理。

### 短剧解说

- 根据字幕剧情生成解说文案并匹配原视频时间段。
- 支持英语、西班牙语、日语、韩语、法语、葡萄牙语、俄语、德语和中文。
- 支持第一人称、第三人称及多种解说风格。
- 生成配音、解说字幕并完成画面、原声和 BGM 混音。

### 卡点混剪

- 使用本地音频分析检测 BGM 节拍。
- 按节拍重新编排视频片段。
- 可选字幕识别、人声保留、发布安全检测和去重处理。

### 剧集智能拼接

- 按用户上传顺序拼接多集短剧素材。
- 使用 FFmpeg 检测结尾黑场和冻结画面。
- 可通过朱雀多模态任务增强慢动作、重播、片尾特效等无效片尾识别。
- 不确定片段采用保守保留策略，去重处理默认开启并允许关闭。

### 通用增强能力

- 系统 BGM、自行上传 BGM 或不使用 BGM。
- BGM 循环、响度标准化及人声/BGM 音量设置。
- 原字幕遮盖、解说字幕生成和字幕样式预览。
- 抽帧、素材叠加、文本叠加、位置与不透明度调整。
- 抽帧式发布安全检测及明确高风险区间移除。
- 失败任务保留素材与配置，可使用原配置重新生成。

## 用户与运营能力

- 邮箱注册、登录、退出和用户任务隔离。
- 新用户积分赠送、任务费用预估、积分冻结、扣除和失败退回。
- 用户积分中心和积分流水。
- 管理后台用户列表、任务列表、阶段耗时、API 用量、失败原因和积分调整。
- 管理员可停用或删除普通用户账号。

当前积分套餐页面为商业化框架，尚未接入真实支付。找回密码功能也尚未完成 SMTP 邮箱验证闭环。

## 技术架构

```text
浏览器前端
  -> FastAPI 接口
  -> 单进程任务队列
  -> 分阶段任务编排器
  -> 朱雀模型网关 / 本地媒体处理
  -> FFmpeg 渲染
  -> 任务产物与 SQLite 数据
```

### 服务端

- Python 3.12+
- FastAPI + Uvicorn
- 单 worker 线程顺序执行任务
- JSON 任务状态与阶段产物
- SQLite 用户、会话、积分和积分流水

### 媒体处理

- FFmpeg：探测、音频提取、片段裁剪、字幕、混音和渲染
- librosa：节拍检测
- soundfile / NumPy：音频分析辅助
- SRT / ASS：解说字幕生成与嵌入

### 模型与外部资源

公网版本的主要付费模型能力通过公司朱雀网关调用：

| 能力 | 配置项 |
|---|---|
| 高光剧情筛选 | `ZHUQUE_HIGHLIGHT_TASK_CODE` |
| 短剧解说文案 | `ZHUQUE_NARRATION_TASK_CODE` |
| 字幕识别 / ASR | `ZHUQUE_ASR_TASK_CODE` |
| 解说配音 / TTS | `ZHUQUE_TTS_TASK_CODE` |
| 发布安全检测 | `ZHUQUE_SAFETY_TASK_CODE` |
| 剧集片尾语义检测 | `ZHUQUE_TAIL_TASK_CODE`，可选增强 |
| 人声分离 | `ZHUQUE_AUDIO_PROCESS_ENABLED` 对应音频处理接口 |

发布安全检测和片尾语义检测需要将临时联系表上传至 OSS。OSS 凭据必须使用最小权限 RAM 身份，并配置临时文件清理或 Bucket 生命周期规则。

代码仍保留部分旧供应商兼容配置作为回退路径，但生产环境默认应使用朱雀资源。真实密钥和鉴权信息不得提交至 Git。

## 目录结构

```text
app/
  main.py                 Web API 与页面入口
  orchestrator.py         任务队列和阶段编排
  auth.py                 用户、会话和管理员权限
  credits.py              积分账户、计费和流水
  jobstore.py             任务目录、状态和产物索引
  config.py               TOML 与环境变量配置
  stages/                 探测、ASR、LLM、TTS、分离、脚本和渲染阶段
static/                    工作台与管理后台前端
tests/                     规则、接口与回归测试
tools/                     运行环境和配置检查工具
assets/bgm/                系统 BGM 素材
config.example.toml        脱敏配置示例
Dockerfile                 容器运行配置
```

运行数据默认位于 `storage/`，不应提交至 Git：

```text
storage/
  auth.db                  用户、会话和积分数据
  jobs/<job_id>/
    job.json               任务状态
    input/                 上传素材
    work/                  中间产物
    output/final.mp4       最终成片
```

## 本地开发

### 环境要求

- Python 3.12 或更高版本
- FFmpeg / ffprobe
- 可访问已配置的朱雀网关和 OSS

### 安装依赖

```powershell
uv sync
```

### 配置

复制 `config.example.toml` 为本地私有 `config.toml`，或通过环境变量注入配置。生产部署优先使用环境变量。

必要配置分为以下几类：

- `STORAGE_DIR`、`FFMPEG_PATH`、`PORT`
- `ZHUQUE_ENABLED`、`ZHUQUE_BASE_URL`、`ZHUQUE_SYSTEM`
- `ZHUQUE_SYSTEM_ID`、`ZHUQUE_STREAM_ID`、`ZHUQUE_AUTH_ID`
- 各功能对应的 `ZHUQUE_*_TASK_CODE`
- `ASR_PROVIDER=zhuque`
- `TTS_PROVIDER=zhuque`
- OSS 的 AccessKey、Bucket 和 Region

禁止在 README、源码、提交记录或公开日志中保存真实密码、API Key、AccessKey Secret、Cookie 和 SSH 私钥。

### 启动

```powershell
uv run uvicorn app.main:app --host 127.0.0.1 --port 8001
```

访问：`http://localhost:8001/`

### 环境检查

```powershell
uv run python tools/check_runtime_setup.py
```

该命令检查 Python 依赖、FFmpeg、系统 BGM 和各模型配置，不主动调用付费 API。完整验证仍需使用代表性素材提交真实任务。

## 自动化测试

```powershell
uv run python -m unittest discover -s tests -p "test_*.py"
```

测试覆盖卡点片段选择、剧情时长规则、失败任务恢复、对白边界、片尾检测、朱雀结果解析与提交重试等逻辑。模型质量、外部网关和 FFmpeg 成片质量仍需通过真实素材回归。

## 容器部署

```bash
docker build -t funcut .
docker run --rm -p 8000:8000 --env-file .env -v funcut-data:/data/storage funcut
```

生产环境必须将 `STORAGE_DIR` 挂载到持久化磁盘，并独立备份数据库和任务目录。当前 Dockerfile 不包含系统 BGM 素材；使用系统曲库前需将 `assets/bgm/` 纳入镜像或以只读卷挂载。

## 当前生产限制

- 任务队列位于单个应用进程内，不适合多实例或高并发部署。
- SQLite 适合内测，正式商业化前应评估迁移至 MySQL 或 PostgreSQL。
- 用户素材和任务产物使用本机持久化目录，尚未完成统一对象存储。
- 支付系统、SMTP 邮箱验证、正式域名和 HTTPS 尚未完成。
- 外部模型调用受朱雀任务并发、超时和上游服务稳定性影响。

## 版本与发布原则

- GitHub `main` 分支是代码事实来源。
- 服务器运行目录只作为部署实例，不代替版本管理。
- 任何模型任务、Prompt、积分规则、接口、数据结构或部署方式变更，都应同步更新 README、PRD 和版本记录。
- 发布前应完成配置检查、自动化测试、真实素材回归、数据库备份和回滚确认。
