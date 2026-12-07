# 多模态:设计与决策记录

> **这是设计记录,不是手册。**用法在 [models.md](../docs/models.md)(`input` 字段与 Pillow)、
> [session-format.md](../docs/session-format.md)(`blocks` 形状)、[how-qi-works.md](../docs/how-qi-works.md)
> (read 工具的图片分支)、[extensions.md](../docs/extensions.md)(扩展怎么返回图片)。
> 本文放**论证、被否掉的方案、以及和 pi / dsh 的对照** —— 写给改动者,不进 wheel、不注入提示词。

## 0. 问题

qi 起初完全不支持图片:用户无从发图,工具读到的图片会被当文本读成一堆替换字符,扩展也没法
交出图片。要补的不是"一个读图工具",而是**一条从字节到 provider 的完整链路**:

```text
文件字节 → 嗅探 → 归一化(缩放/转格式/EXIF) → 内容块 → 事件 → 上下文 → 落盘 → 回放/导出/压缩
```

任何一环断掉,表现都不是"难看",而是**图静默消失**或者**整段会话被 provider 拒绝**。所以实现
被拆成 M1–M4 四个里程碑,每个环节都单独钉了测试(`tests/test_multimodal.py`、`tests/test_media.py`)。

## 1. 参照物:pi 与 dsh 怎么做的

### 1.1 存储:内联 base64 进会话文件,不存外部文件

pi 的会话 JSONL 里,一张图就是 entry 里的一段 base64;`~/.pi/agent/` 下**没有** `attachments/`
之类的目录(本机实测:121 个 image block / 39.5MB 全在 JSONL 里)。dsh 同理。

qi 一开始走过**内容寻址 + 附件目录**的方案(图片按 sha256 存 `~/.qi/agent/attachments/`,
entry 里只留 ref),被否掉了,四条理由 —— 后两条是真正致命的:

1. **路径可变,而对话是历史。** 对话每轮都要重放一遍;路径是"现在"的事实,重放的是"当时"。
2. **文件会消失,而会话不会。** 会话有 `fork_at`(`src/qi_agent/session.py:725`),复制粘贴会话文件、
   发给别人、从备份恢复 —— 只要 ref 指向的文件不在原地,图就永久丢了。
3. **每轮重压投影 → provider 提示缓存全 miss。** 若图片在上下文里只是一条 ref,那每轮都要
   读盘 + base64 编码 + 投影,发出去的字节前缀就变了,provider 的 prefix cache 每次归零。
4. **TOCTOU。** 同一路径两次读取之间文件可能已被改写 —— 模型两次看到的"同一张图"不一样。

代价说清楚:会话文件会变大(一张 4K 截图缩完仍是几百 KB 到几 MB)。换来的是
**导出/重开/复制会话都还是一个文件**,以及与 pi 的会话互相可读。

### 1.2 归一化:进入历史前就压缩,而不是在请求时

pi 在 `dist/core/agent-session.js:436-447` 调 `normalizeToolResultImages`,注释是:

> Oversized images make the provider reject the whole conversation, not just the offending turn,
> so normalize them once as they enter history.

这句话决定了 qi 的整个位置选择:**归一化必须在写进历史之前**。因为一旦超限的图落进 JSONL,
之后每一轮重放都会带着它,每一轮都被拒绝 —— 用户会以为"这个会话坏了"。

qi 落在 `media.process_image()`(在 `read` 工具里、生成 `blocks` 之前),阈值照抄 pi 的默认值:
`max_width/max_height = 2000`、`max_bytes = 4.5MB`、`jpeg_quality = 80`。

### 1.3 形状:`tool` 角色带图要拆成两条

provider 大多不接受 tool 消息里放 image。pi 的 `convertMessages` 是:

```text
assistant(tool_calls) → tool("Read image file …") → user([{text:"Attached image(s) from tool result:"}, {image}])
```

连续多个带图的 tool 结果**合并成一条** user 消息,而不是每条图一条。qi 照着做
(`build_provider_messages`,`src/qi_agent/llm.py`) —— 并且把"合并"和"不支持图时换占位文本"
这两件事都收在那**一个函数**里,理由是:请求形状的 bug 只在真 provider 上才暴露,最好只有一个
地方能写错。

## 2. 关键决策

### D1 `input` 是**声明**,不是探测

`models[].input` 缺省 `["text"]`,写了 `"image"` 才会真收到图。qi **不去探测**模型能力
(发一张 1x1 的图试错?那会把错误混进正常请求里,还会污染 usage)。

口径:**宁可漏标,不可多标。** 多标 = 每次带图请求都被 provider 打回,报错在 provider 侧,
和"图太大"的报错长得一样;少标 = 模型少看一只眼,用户随时能自己改 `models.json` 补上。

预置表的标注逐条核过厂商文档,只标官方明确写了图像输入的:deepseek-flash、glm-5.3-flash、
qwen3.7-plus / qwen3.8-max / qwen3.8-flash、kimi-k3、mimo-v2.6-*、MiniMax-M3、claude-sonnet-5-5、
gpt-5.6-sol / luna。明确写了"仅文本"的(deepseek-v4-pro、glm-4.7/5.2/5.3/5.3-highspeed)**绝不标**,
有测试钉着(`test_preset_marks_only_verified_vision_models`)。

`input` 用"模型级覆盖"而不是新字段:它和 `api` / `baseUrl` 是同一类东西(这个模型的属性),
而且 `with_preset_providers` 的兜底与物化两条路共用 `model_entry()`,改一处两端生效。

### D2 纯文本不写 `input` 键

`model_entry()` 只在 `"image" in model.input` 时才写 `entry["input"]`。缺省即纯文本 ——
否则每个 models.json 都多一行噪音,而它 99% 的模型都是纯文本。

### D3 不支持图的模型:块换成占位文本,**不删块**

删块会让上下文前言不搭后语(模型看到"用户说:看这张图"然后什么都没有)。占位文本是
`[image omitted because this model accepts text only]`,另有一条 `[image omitted: block has no data]`
专门报"块本身坏了" —— 这两个原因**必须分开报**,否则排查时根本分不清是模型能力问题还是数据问题。

### D4 带图的工具结果破例进跨轮上下文

qi 的既有设计是**工具结果不进跨轮上下文**(`type=tool` entry,`_history()` 只读 `message`)。
理由成立:文本结果能重新读、重跑。但**图片不能** —— 它无法用文本重建。若也跟着丢,
模型读完截图下一轮就会问"图呢",而用户会觉得"我明明给它看过"。

所以开了**最小例外**:只有 `blocks` 里含 image 的 `tool` entry 才进上下文,纯文本工具结果
维持原样(零提示词回归)。形状是 `user` 消息而不是 `tool` —— 那条记录早过了它配对的
`tool_call_id`,孤儿 tool 消息在部分 provider 上是硬报错。

同一口径必须同步到压缩层:`compaction.is_context_entry()` 认带图的 tool,否则压缩会把它们
当"可吞的元数据"吞掉。

### D5 压缩预算:一张图算 4800 字符

`compaction.entry_tokens()` 原来对 `content` 一律 `estimate_tokens(str(content))`。图片的
base64 有几 MB,`str()` 之后按 chars/4 算就是几十万 token —— **刚读一张图就自己触发压缩**,
把整段对话压掉。

pi 的做法是把 image block 按固定的 `ESTIMATED_IMAGE_CHARS = 4800` 计(来自 `dist/core/compaction.js`
的 sourcemap)。qi 照搬这个数,并把估算逻辑收成 `content_chars()` / `content_tokens()` 两个函数:
`str` 走 `len()`,块数组逐块算。

### D6 `result` 截断,`blocks` 不截断

落盘时 `result` 仍受 `MAX_TOOL_ENTRY_CHARS = 8000` 封顶,但 `blocks` 原样写。
**截一半 base64 就是个解码不了的坏图**,而且报错会指向 provider,极难查。要么整块留,要么完全不留。

### D7 每处"存不住"的地方各自降级,不报错

| 位置 | 降级方式 |
| --- | --- |
| 摘要模型输入 | `[Image: image/png (800x600)]` 一行占位(它不需要看像素,但**必须知道那里有张图**) |
| HTML 导出 | 内联 data URI 的 `<img>`(单文件自包含是导出的全部意义) |
| TUI 回放 | `[图片 800x600 image/png]` |
| TUI `/fork` | 同回放(把文本放回编辑器) |
| 不支持图的模型 | 占位文本(见 D3) |

一条通用规矩:**`list` 型 `content` 绝不能被 `str()`**。那会变成 Python repr,
回放里就是一屏 base64。这条在四处都写了注释 —— 因为它每次都是同一个错。

### D8 Pillow 是可选的

`pip install 'qi-coding-agent[image]'`。不装也**能读限内的图**(magic 嗅探 + 尺寸解析都是手写的,
不依赖 Pillow);只有需要真缩放的图才需要它,缺了会返回一条说清尺寸、体积、以及怎么装的错误说明。

为什么不做成必装:core 只需要"把模型/工具说的话转发出去",图像编解码不是它的事;15MB 的
wheel 会让不读图的人也付下载与体积的账。

## 3. 实现分层

| 层 | 文件 | 职责 |
| --- | --- | --- |
| 图像处理 | `src/qi_agent/media.py` | `detect_image_mime` / `process_image` / `ProcessedImage.block()` / `format_dimension_note` |
| 工具 | `src/qi_agent/tools/__init__.py` | `read` 的前 1KB 嗅探 → 图片分支 → `ToolOutcome(blocks=…)` |
| 能力声明 | `src/qi_agent/config.py` + `presets.py` | `ResolvedModel.input` / `supports_image` / 预置表标注 |
| 请求形状 | `src/qi_agent/llm.py` | `build_provider_messages()`(唯一边界)/ `text_of_content()` |
| 透传 | `src/qi_agent/runner.py` | `ToolOutcome.blocks` → `tool_result` patch → `tool_end.data.blocks` → 上下文消息 |
| 上下文 | `src/qi_agent/runtime.py` | `_persist_tool` 落 `blocks`;`_history` 把带图 tool 转成 user 消息 |
| 预算 | `src/qi_agent/compaction.py` | `ESTIMATED_IMAGE_CHARS` / `content_chars` / `is_context_entry` / `serialize_conversation` |
| 前端 | `export_html.py` / `tui.py` | `<img>` / `[图片 …]` |
| 扩展面 | `extensions.py` / `tools/__init__.py` `ToolContext` | `ctx.model.supportsImage` / `ctx.model_input` |

`read` 的嗅探只读前 1KB:文本文件占绝大多数,为嗅探把整份几 MB 的 JSONL 读进内存是纯浪费。

## 4. 与 pi 的剩余差异

- **EXIF 方向**:pi 在 `dist/utils/exif-orientation.js` 里对 JPEG 单独解析 EXIF 做方向校正;
  qi 直接交给 Pillow 的 `ImageOps.exif_transpose`(**先转正再读尺寸** —— 反过来会得到旋转前的
  宽高,后面的缩放与坐标说明全错)。不装 Pillow 时方向可能不正,但不影响"能不能看" ——
  这是刻意的取舍:手写 EXIF 解析要覆盖 HEIF/TIFF 的边角,收益不足以抵掉维护成本。
- **多图上限**:pi 对单次请求的图片数有上限;qi 目前没有限制(provider 会自己拒)。若真出问题,
  该加在 `build_provider_messages()` 里 —— 那是唯一边界。
- **视频/音频**:两者都只做图片。`input` 字段的语义已经留了空间(`["text","image","video"]`),
  但工具侧没有任何产出视频块的路径。

## 5. 验收

- `tests/test_media.py`(19 项):magic 嗅探、PNG/JPEG/WEBP/GIF 尺寸、Pillow 缺失时小图仍能过 /
  大图报 `_NEED_PILLOW`、EXIF 转正后尺寸、RGBA→JPEG 白底、降质阶梯压到 `max_bytes` 之下。
- `tests/test_multimodal.py`(37 项):内容块契约、请求投影、tool+user 拆分与合并、能力闸门、
  预置表标注口径、`blocks` 落盘不截断、`_history` 破例与回归(纯文本仍不进)、压缩预算 4800、
  摘要占位、HTML data URI、TUI 回放占位。
