# 视频原生进模型：设计备忘（v0.2.40 附）

> 状态：**设计未实施**。v0.2.40 交付的是帧序列降级方案（`watch` 工具）；本文记录「原生视频块」
> 为什么今天做不了、要做需要动谁、以及两端已探明的硬事实。2026-12-11 两端调查 + basalt 实测。

## 1. 为什么插件层做不了原生视频

DSH 宿主（调查时 0.2.2-rc.5，Desktop app.asar）三处硬闸，任一处都足以阻断：

1. **内容块词表无 video**：`@deepseek-ai/dsh-llm` 的 `ContentBlockMap` 只有
   `text | reasoning | image | file | tool-call | tool-addition | tool-removal`
   （`dsh-llm/src/types.ts:144-152`）。该 map 虽可 declaration-merging 扩展，但注释要求
   「新核心块必须同时落地 adapter、UI、compaction 支持」（`types.ts:139-143`）。
2. **适配器序列化硬闸**：`dsh-llm-deepseek/src/serialize.ts:66-68` 对非 `image` 块直接
   `unsupported(...)`；wire 形状里 user/tool-result 只有 text + image
   （`wire-types.ts:3-7`），无 video_url / multipart 通道。
3. **附件服务无视频**：`ctx.attachments` 只有 `saveImage`（png/jpeg/webp/gif 白名单）与通用
   `saveFile/saveFileStream`（逐字节存、模型侧投影成 handle 文本）；全树无 `saveVideo`
   （`dsh-attachment/src/index.ts:77+`）。宿主 README 明说「audio and video have no
   dedicated handling yet」（`dsh-attachment/README.md:118`）。

工具 output 只能渲染成现有块类型（`dsh-tools` 的 `output.render(args, value): ContentBlock[]`），
所以插件无论怎么声明，模型侧拿到的视频最多是「帧序列 ImageBlock」或「FileBlock（一行 handle 文本）」。

## 2. 模型侧（basalt v0.7.2）已就绪的契约（实测打通）

```json
{"type": "video_url", "video_url": "C:\\path\\clip.mp4"}
```

- `video_url` 接受路径 / `{"url":...}` / data-URL；llama.cpp 形 `input_video`、Anthropic 形
  `{"type":"video","source":...}` 也实测通过；part 级可选 `fps`（≤60）、`max_frames`（4~768）。
- 打不通的形状：`{"type":"video","video":<path>}`（400）、顶层 `"videos":[...]`（静默忽略）。
- 采样：2 帧/秒均匀取 4~768 帧（不足 4 抬到 4）；所有帧缩放到同一尺寸适配 `--video-max-tokens`
  （Qwen4-35B-A3B 默认 12288 image tokens）。计量实测：320×240×1s ≈ 178 tokens；同字节重复请求命中缓存。
- **不读音频、不读旋转元数据**（竖屏手机视频会横着进模型）——帧序列路线用 ffmpeg 自动旋转反而修了这个坑。
- 限制：单视频 ≤1 GiB、单请求视频总量 ≤1 GiB；解码依赖机器上的 FFmpeg 6–9。

## 3. v0.2.40 交付的降级方案：`watch` 工具

`cvision/video.py`（ffprobe 元数据 + ffmpeg 抽帧，旋转自动转正）→ `cvision/cli_video.py`（JSON 契约）
→ 宿主 `watch` 工具（`src/index.ts`）：逐帧 `ctx.attachments.saveImage` → ImageBlock 序列 + meta 文本。
采样口径对齐 basalt（2fps、≤16 帧、长边 ≤768）。测试缝：`videoRunner`（同 `inputRunner` 套路）。

代价（相对原生视频）：token 更高（每帧独立计 image tokens）、无真正的时间连续性感知、
音轨永远不进模型。收益：今天就能用、零宿主改动、旋转坑被修掉。

## 4. 原生视频块要做需要动谁（宿主侧改造清单）

1. `dsh-llm`：`ContentBlockMap` 加 `video` 块（attachment ref + mime + 时长 + 帧采样参数）；
   附件服务加 `saveVideo`（或通用文件通道升级出 mime/时长元数据）。
2. `dsh-llm-deepseek`（及未来 basalt 兼容适配器）：wire 加 `video_url` part 的序列化；
   `serialize.ts` 放行 video 块；`MODEL_MODALITIES` 加 video。
3. compaction / UI：视频块的折叠与回放 UI（宿主 README 已把音视频列为 future）。
4. 插件侧跟随：`watch` 加 `native=true` 分支——有 video 块通道时传 ref + 采样参数，
   否则回帧序列；meta 里声明走了哪条路。

优先级判断：等宿主把音视频列为正式功能再做插件跟随；插件单方面塞自定义块会在
`serialize.ts` 撞 unsupported 硬闸，纯浪费。

## 5. 未决问题

- 视频块的 token 计量与 compaction 策略（原生 2fps 采样 vs 帧序列的 token 账）。
- 音频轨：宿主若未来做音频块，basalt 当前不读音轨——模型侧也要跟进。
- 多视频单请求的总量预算（basalt 限 1 GiB/请求）。