# clipflow

本地部署的 AI 卡点混剪工作台。上传多个视频 + 一段背景音乐,自动完成高光识别、
节拍检测、卡点剪辑与合成导出。核心架构为"剪辑脚本 JSON 驱动":分析阶段产出
一份带时间码的剪辑脚本,渲染层只按脚本执行,分析与执行完全解耦。

## 安装与体验(第一次拿到这个项目)

1. 解压后双击 **`setup.bat`**,等它自动装好环境(首次约 2-5 分钟,需联网)
2. 打开 `config.toml`,填入 API Key(找项目负责人要:`dashscope_api_key`、
   `[llm] api_key`、`[aliyun_ims]` 人声分离参数)
3. 双击桌面上的 **clipflow** 快捷方式,浏览器会自动打开工作台

体验须知:剧情混剪需要几分钟(字幕识别+AI 分析+渲染);成品时长为目标时长的
80%~115%(以完整场景为单位剪辑);"保留人声"走云端分离,较慢且计费。

## 开发者运行

```powershell
uv sync                                   # 安装依赖(首次约 1-2 分钟)
uv run uvicorn app.main:app --port 8000   # 启动
# 浏览器打开 http://localhost:8000
```

配置在 `config.toml`:ffmpeg 路径、阿里云百炼 API Key、阿里云 IMS/OSS 人声分离参数。

> ⚠️ 本机(无独显)必须使用 libx264 软件编码,已在代码中写死。
> 不要改用 h264_qsv —— Intel 核显驱动会挂起(LiveKernelEvent 141)导致进程崩溃。

## 架构

```
上传素材 ─▶ probe 探测 ─▶ audio_prep 音频提取 ─▶ highlights 高光识别
        ─▶ beats 节拍检测 ─▶ subtitles 字幕识别(可选) ─▶ script 卡点脚本 ─▶ render 渲染
```

- **任务编排**: `app/orchestrator.py`,worker 线程逐阶段执行,任一阶段失败即终止并落盘错误
- **任务存储**: `storage/jobs/{id}/`(input / work / output + job.json),无数据库
- **中枢数据结构**: `work/script.json` 剪辑脚本 —— 渲染只认这份 JSON;
  segments 已预留 `ost` / `narration_text` 字段,v1.1 的 LLM 解说稿直接填入同一结构
- **前端**: `static/` 纯 HTML+JS(SSE 实时进度),后续可平滑替换为 Vue 3

## 路线图

- **v1.0(当前)**: 多视频上传+BGM、高光识别(场景切换+能量打分)、fun-asr 字幕识别、
  字幕遮罩(boxblur)、卡点剪辑、渲染导出
- **v1.0.x**: 保留原声选项、响度归一化(loudnorm)、单步重试、任务删除
- **v1.1**: LLM 功能脚本/解说稿生成(接阿里百炼 qwen)、TTS 配音、解说稿与画面对应剪辑
- **v1.2+**: 阿里云 IMS 人声分离、视觉 LLM 高光打分、Vue 前端
