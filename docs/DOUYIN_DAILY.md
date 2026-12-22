# 抖音 Story 日报导出

本工具读取现有公开归档，不重新采集 Instagram，不修改索引或媒体库。
仅生成本地待审核投稿包；不登录抖音、不保存账号凭证、不直接发布。
使用前请阅读 [MEDIA_RIGHTS.md](../MEDIA_RIGHTS.md)，确认具备拟再分发所需权限或合法依据。音频权利需要单独核实。

## 使用方法

需要 Python 3.10+、FFmpeg（含 libx264/AAC）和 ffprobe。
先更新本地 main（功能合并后）或检出本功能分支，确保索引已完成当日归档同步。

```bash
# 只检查昨日（UTC+8）的 Story 清单，不下载媒体
python tools/douyin_daily.py

# 指定历史日期预览
python tools/douyin_daily.py --date 2026-11-29

# 确认权利后生成本地待审核投稿包，目录须在仓库之外
python tools/douyin_daily.py --date 2026-11-29 --render --confirm-rights --output-dir ../douyin-outbox
```

Windows 可在 PATH 中配置 FFmpeg，也可传入 `--ffmpeg` 和 `--ffprobe` 指向现有安装。
可用 `--media-root` 指向已检出的媒体分片根目录，以避免重复下载；字节数及 SHA-256 校验仍会执行。
`--still-seconds` 默认 4 秒，`--mute` 可移除所有源音频（不能替代画面版权检查）。

## 格式和规则

- 按 UTC+8 已结束的自然日，以 Story 原始发布时间和 PK 排序；排除 Post/Reel。
- 只读取索引指向的固定 commit 主媒体，不使用缩略图。
- 1080×1920，30 FPS，H.264/yuv420p、AAC 48 kHz 立体声；比例不符时等比缩放并黑边填充。
- 静态照片默认 4 秒；视频保留视觉流长度；原有音频保留，无声素材填充静音。不会人为加速或截断超长日报。
- 不烧录额外账号标题或水印，不遮挡原始 Story。封面取第一帧。
- 输出一个日期目录，包含 `daily.mp4`、`cover.jpg`、`caption.txt`、`manifest.json`。
- 同日期同清单重复执行复用已校验的输出；后续索引出现迟到素材时停止并提示人工复核，不悄悄生成第二份投稿。
- 没有 Story 时不输出文件。下载、校验或转码失败时不生成最终日期目录。
- manifest 的 awaiting_review 只代表待审核，绝不代表已经发布。

## 日更接入

建议在 UTC+8 上午、上游归档及公开索引同步成功后运行，而非仅依赖固定时间假设素材已经完整。
默认日期为昨天；不要为了补抓迟到内容而重复发布同一天。
人工核对画面、音频权限、时长、抖音当时的文件大小与投稿限制后，从创作者中心提交。
授权 API 发布需要另行接入账号授权、接口权限、平台审核及发布回执去重机制。
当前实现不会自动投稿，也不会上传生成的视频至公开仓库或 Actions artifact。

## 测试

```bash
python -m unittest discover -s tests -p test_douyin_daily.py -v
```

混合媒体测试使用合成色块和正弦音，不需要外网或真实 Story。
