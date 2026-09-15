# FunCut BGM 库

当前已接入 52 首音乐，包括 22 首 Mixkit 音乐和 30 首 YouTube Audio Library 音乐，按短剧常用情绪分为 6 类。Pixabay 仍作为后续候选来源，未完成逐首授权归档前不进入曲库。

使用规则：

1. 只把已确认授权的音频文件放入对应分类目录。
2. 文件名必须与 `manifest.json` 里的 `file` 字段一致。
3. 每首曲子需要保留下载页、license 页面截图或证书。
4. Pixabay 曲目建议下载并保存 License Certificate；YouTube 可能出现 Content ID claim，需要凭证申诉。
5. Mixkit 曲目上线前也需要保存下载页和 license 截图。
6. “可商用”不代表 YouTube 等平台绝不会误触发 Content ID；遇到申诉时以曲目来源页、授权页和下载记录为依据。
7. `manifest.json` 中的 `last_verified` 表示最近一次统一核验日期；新增曲目必须填写来源、授权、作者、时长和适用场景。
8. YouTube Audio Library 本批 30 首曲目仅选择许可元数据标记为无需署名的条目；核验记录见 `licenses/youtube-audio-library-2026-09-11.md`。

目录：

- `suspense/` 悬疑、紧张
- `revenge/` 复仇、爽感
- `romance/` 情感、虐恋
- `sweet/` 甜宠、轻松
- `beat/` 卡点、节奏
- `common/` 通用铺底
