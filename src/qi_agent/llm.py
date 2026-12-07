"""LLM 客户端(llm.py):协议 + litellm 实现(A4)。

一次 chat 返回:文本 或 工具调用列表。Router 与 Runner 共用(按 models.json 的 default/router)。
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import threading
from collections.abc import AsyncGenerator, AsyncIterator
from dataclasses import dataclass, field
from typing import Any, Protocol, cast, runtime_checkable

from .config import ResolvedModel, merge_headers
from .auth import AuthStore, resolve_key, resolve_value
from .provider_headers import builtin_provider_headers


@dataclass
class ToolCallOut:
    id: str
    name: str
    args: dict


#: 多段内容的块形状(pi 的 `TextContent` / `ImageContent`)。
#:
#: 图像块采取 **pi 的内联形态**:`{"type": "image", "data": <base64>, "mimeType": ...}`。
#: 字节就存在会话 JSONL 里,不做内容寻址 —— 这样 `--export` 出来的一个文件就是全部,
#: 不会出现“会话还在、图没了”的悬空引用。代价是同一张图读两次会存两份(pi 同款取舍)。
#:
#: 为什么存**内部形状**而不是直接存 OpenAI 的 `image_url`:`to_dict()` 是唯一的协议边界,
#: 形状在这里换一次,会话文件就与 provider 解耦(将来要换 `input_image`、要加 `detail`
#: 都不用动存量会话)。
ContentBlock = dict[str, Any]

#: 图像块送不出去时的占位前缀。模型看见它就知道“这里有张图,但我看不了”——
#: 比静默丢块好:静默丢会让模型以为自己读了个空文件。
#: 措辞对齐 dsh 的 `textOnlyImageText()`。
_IMAGE_OMITTED = "[image omitted because this model accepts text only]"

#: 块本身坏了(没有 `data` / 不是 base64)—— 与「模型看不懂」是两个不同的原因,
#: 该说得不一样:前者是数据问题(工具/扩展写坏了),后者是模型能力问题。
_IMAGE_BROKEN = "[image omitted: block has no data]"


def build_provider_messages(messages: list[ChatMessage], *,
                            supports_image: bool) -> list[dict]:
    """内部消息 → provider 的 messages 数组(litellm / OpenAI 形状)。

    两件事在这里做,且只有这里做:

    1. **图像块投影**:内部 ``{"type":"image","data":...}`` → ``{"type":"image_url",
       "image_url":{"url":"data:..."}}``;模型看不看图都出同一个函数,不看图时
       降级成占位文本。

    2. **tool 角色带图时拆成 tool + user**:OpenAI 兼容协议里 ``role="tool"`` 的 content
       只能是字符串/纯文本,塞 ``image_url`` 会 400;而 ``role="user"`` 接图。于是把
       图像搬到紧随其后的一条 user 消息里 —— 这正是 pi ``convertMessages`` 的做法:

       ``assistant(tool_calls)`` → ``tool("Read image file ...")`` →
       ``user([{text:"Attached image(s) from tool result:"}, {image_url}])``

    连续的多条 tool 消息(模型一轮并发调多个工具)**合并成一条 user 附图**,
    而不是每条各发一个 user —— 少几条消息,也少几句重复说明。
    """
    out: list[dict] = []
    i = 0
    total = len(messages)
    while i < total:
        msg = messages[i]
        if msg.role != "tool":
            d: dict = {"role": msg.role,
                       "content": _project_content(msg.content,
                                                   supports_image=supports_image)}
            if msg.tool_calls:
                d["tool_calls"] = [
                    {"id": c.id, "type": "function",
                     "function": {"name": c.name,
                                  "arguments": json.dumps(c.args, ensure_ascii=False)}}
                    for c in msg.tool_calls
                ]
            if msg.tool_call_id:
                d["tool_call_id"] = msg.tool_call_id
            out.append(d)
            i += 1
            continue

        # ── 一段连续的 tool 消息 ──
        images: list[ContentBlock] = []
        j = i
        while j < total and messages[j].role == "tool":
            tool_msg = messages[j]
            text_part = text_of_content(tool_msg.content)
            blocks = ([] if isinstance(tool_msg.content, str) else tool_msg.content)
            has_image = any(isinstance(b, dict) and b.get("type") == "image"
                            for b in blocks)
            # 只有图没文本时给一句说明:有些 provider 不接受空 content。
            # 但**模型不看图时不能说 “see attached image”** —— 它并不会收到图,
            # 那句会让它去找一个永远不存在的附件。说清楚是档位问题。
            if has_image:
                fallback = "(see attached image)" if supports_image else _IMAGE_OMITTED
            else:
                fallback = "(no tool output)"
            out.append({"role": "tool",
                        "tool_call_id": tool_msg.tool_call_id or "",
                        "content": text_part.strip() or fallback})
            if has_image and supports_image:
                images.extend(b for b in blocks
                              if isinstance(b, dict) and b.get("type") == "image")
            j += 1
        if images:
            attached: list[ContentBlock] = [
                {"type": "text", "text": "Attached image(s) from tool result:"}]
            for block in images:
                url = _image_url_of(block)
                if url is not None:
                    attached.append({"type": "image_url", "image_url": {"url": url}})
            if len(attached) > 1:
                out.append({"role": "user", "content": attached})
        i = j
    return out


def text_of_content(content: str | list[ContentBlock]) -> str:
    """取文本部分(丢掉图像块)。落盘摘要、搜索、token 估算都用它。"""
    if isinstance(content, str):
        return content
    parts = [str(b.get("text") or "") for b in content
             if isinstance(b, dict) and b.get("type") == "text"]
    return "\n".join(p for p in parts if p)


def _image_url_of(block: ContentBlock) -> str | None:
    """图像块 → `data:` URL;形状不全就返回 None(调用方降级成文本)。"""
    data = block.get("data")
    if isinstance(data, str) and data:
        return f"data:{block.get('mimeType') or 'image/png'};base64,{data}"
    return None


def _project_content(content: str | list[ContentBlock], *,
                     supports_image: bool) -> str | list[ContentBlock]:
    """内部块 → 请求形状(`build_provider_messages()` 用):图像块换成 OpenAI 的 `image_url`。

    模型看不了图时**不删块**,把图换成一行可解释的占位文本 —— 内容层不降级、
    只有渲染层降级(见 design/multimodal.md 的原则 ①)。
    """
    if isinstance(content, str):
        return content
    out: list[ContentBlock] = []
    for block in content:
        if not isinstance(block, dict):
            continue
        if block.get("type") != "image":
            out.append(block)
            continue
        url = _image_url_of(block)
        if url is None:
            out.append({"type": "text", "text": _IMAGE_BROKEN})
            continue
        if not supports_image:
            out.append({"type": "text", "text": _IMAGE_OMITTED})
            continue
        out.append({"type": "image_url", "image_url": {"url": url}})
    # 只剩空文本块就和空串等价:让调用方走“没内容”的判断,不发空 content 数组。
    if all(b.get("type") == "text" and not b.get("text") for b in out):
        return ""
    return out


@dataclass
class ChatMessage:
    role: str                    # system|user|assistant|tool
    #: 文本 = 纯字符串;**多段内容**(文本 + 图)是块列表。
    content: str | list[ContentBlock] = ""
    tool_calls: list[ToolCallOut] = field(default_factory=list)
    tool_call_id: str | None = None

    @property
    def text(self) -> str:
        """文本部分(只读视图):日志、摘要、诊断都该用它,别直接 `str(content)`。"""
        return text_of_content(self.content)

    def to_dict(self) -> dict:
        """**内部/事件**形状(块原样透传,不投影成 provider 形状)。

        请求形状走 `build_provider_messages()` —— 那里才需要知道模型看不看得懂图。
        """
        d: dict = {"role": self.role, "content": self.content}
        if self.tool_calls:
            d["tool_calls"] = [
                {"id": c.id, "type": "function",
                 "function": {"name": c.name, "arguments": json.dumps(c.args, ensure_ascii=False)}}
                for c in self.tool_calls
            ]
        if self.tool_call_id:
            d["tool_call_id"] = self.tool_call_id
        return d


@dataclass
class ChatResponse:
    """一次非流式回复。`reasoning` = 思考内容(pi 的 thinking block),不算回答。"""

    text: str = ""
    tool_calls: list[ToolCallOut] = field(default_factory=list)
    usage: dict = field(default_factory=dict)
    reasoning: str = ""


class LLMClient(Protocol):
    """**最小**契约:只要求 `chat()`。

    流式是**可选增强**(见 `StreamingLLMClient` 与 `stream_llm`):第三方实现与测试替身
    只写 chat 也能跑,代价是前端拿到单块文本而非逐字。
    """

    async def chat(self, messages: list[ChatMessage], tools: list[dict] | None = None,
                   temperature: float | None = None) -> ChatResponse: ...


class StreamingLLMClient(Protocol):
    """可选增强:提供 `astream()` 即可逐字流式。

    实现方**不要**在工厂函数里起后台资源;它是一个普通的异步生成器。
    """

    def astream(self, messages: list[ChatMessage], tools: list[dict] | None = None,
                temperature: float | None = None) -> AsyncIterator[LLMDelta]: ...


@runtime_checkable
class ThinkingLLMClient(Protocol):
    """可选增强:支持思考级别(pi 的 thinkingLevel → `reasoning_effort`)。

    单独一个协议而不是塞进 `LLMClient`:很多实现(测试替身/第三方)没有思考概念,
    不该被强迫实现一个空属性。用 `isinstance` 在运行期判定是否真的可设。
    """

    thinking_level: str
    reasoning_dropped: bool
    """provider 拒过 reasoning_effort 吗(UI 据此提示一次)。"""


@dataclass
class LLMDelta:
    """流式增量。契约:**0+ 个文本块,然后恰好一个 `finished` 块**。

    最终文本 = 所有文本块拼接;`tool_calls` 与 `usage` **只在** `finished` 块上。
    这一形状让消费者(AgentRunner)只需处理一种情况,而不是"有的实现流式、有的不流式"。

    `reasoning` 是思考内容(pi 的 thinking block):与 `text` 分开流式,**不算**最终回答。
    """

    text: str = ""
    reasoning: str = ""
    finished: bool = False
    tool_calls: list[ToolCallOut] = field(default_factory=list)
    usage: dict = field(default_factory=dict)


THINKING_LEVELS: tuple[str, ...] = ("off", "minimal", "low", "medium", "high", "xhigh", "max")
"""思考级别(对齐 pi 的 thinkingLevel)。`off` = 不请求思考。

这里只列**具体档位**;`default`(不指定档位,由 provider 决定)是另一个哨兵值,
见 `THINKING_LEVEL_DEFAULT`。把两者分开,是为了不改变 pi 的档位顺序与语义。
"""

THINKING_LEVEL_DEFAULT = "default"
"""不指定思考档位:请求里**不带** reasoning 参数,由 provider / 账号自己的默认值决定。

与 `off` 的区别:`off` 是"明确要求不思考"(qi-lab 会发 `reasoning_effort="none"`),
`default` 是"这一项不设置"。对默认就会思考的模型,前者真的关,后者仍会思考。
"""

THINKING_LEVEL_CHOICES: tuple[str, ...] = (THINKING_LEVEL_DEFAULT, *THINKING_LEVELS)
"""界面上可选的档位(Default 在首位)。API / 设置 / `--thinking` 都接受这一组。"""

DEFAULT_THINKING_LEVEL = "medium"
"""没配任何级别时的默认档(pi `core/defaults.js` 的 `DEFAULT_THINKING_LEVEL`)。

注意与 `normalize_thinking_level` 的区别:后者是**写歪的值的兑底**(一律 `off`),
这里是**什么都没写时的生效值** —— pi 两处行为不同,不要拿一个去顶另一个。"""

# qi 经 litellm 传 reasoning_effort;litellm / 各 provider 只认 minimal/low/medium/high,
# 所以 xhigh / max 收敛到 high(pi 的 provider 侧有原生 xhigh/max,litellm 没有)。
_EFFORT_MAP = {"minimal": "minimal", "low": "low", "medium": "medium",
               "high": "high", "xhigh": "high", "max": "high"}


def normalize_thinking_level(value: str | None) -> str:
    """级别归一:未知值一律当 `off`(不能因为 settings 里写错就让请求带上怪参数)。

    "没给值"与"给了个不认识的值"在调用点合流 —— 但**默认档**的判断不在这里(那是
    `DEFAULT_THINKING_LEVEL` 的事,由 runtime 装配时决定)。
    """
    level = (value or "").strip().lower()
    if level == THINKING_LEVEL_DEFAULT:
        return level
    return level if level in THINKING_LEVELS else "off"


def reasoning_text_of(obj: object) -> str:
    """从 litellm 的 delta / message 里取思考内容。

    各 provider 字段名不一:`reasoning_content`(DeepSeek/Qwen 系)、`reasoning`
    (OpenAI 兼容网关)、`thinking`(Anthropic 系,可能是块列表)。统一成字符串。
    """
    for attr in ("reasoning_content", "reasoning", "thinking"):
        value = getattr(obj, attr, None)
        if value is None and isinstance(obj, dict):
            value = obj.get(attr)
        if not value:
            continue
        if isinstance(value, str):
            return value
        if isinstance(value, list):     # Anthropic 风格块列表
            parts = []
            for item in value:
                if isinstance(item, str):
                    parts.append(item)
                elif isinstance(item, dict):
                    parts.append(str(item.get("thinking") or item.get("text") or ""))
                else:
                    parts.append(str(getattr(item, "thinking", "") or ""))
            return "".join(parts)
        return str(value)
    return ""


async def chat_as_stream(llm: LLMClient, messages: list[ChatMessage],
                         tools: list[dict] | None = None,
                         temperature: float | None = None) -> AsyncIterator[LLMDelta]:
    """把一次非流式 `chat()` 合成为流:整段文本作为**单块** + 一个终止块。

    两处用途:(a) 实现方只有 chat(第三方/测试替身);(b) 流式打不开时的降级。
    """
    resp = await llm.chat(messages, tools=tools, temperature=temperature)
    if resp.reasoning:
        yield LLMDelta(reasoning=resp.reasoning)
    if resp.text:
        yield LLMDelta(text=resp.text)
    yield LLMDelta(finished=True, tool_calls=resp.tool_calls or [], usage=resp.usage or {})


async def stream_llm(llm: LLMClient, messages: list[ChatMessage],
                     tools: list[dict] | None = None,
                     temperature: float | None = None) -> AsyncGenerator[LLMDelta, None]:
    """统一调用入口:实现方有 `astream()` 就流式,否则用 chat 合成单块。

    返回**异步生成器**(而非裸 AsyncIterator):调用方需要在中断时 `aclose()` 它,
    把底层请求就地关掉。
    """
    astream = getattr(llm, "astream", None)
    if astream is None:
        async for delta in chat_as_stream(llm, messages, tools, temperature):
            yield delta
        return
    async for delta in astream(messages, tools=tools, temperature=temperature):
        yield delta


# litellm 前缀按 api 类型推导(不预置 provider 名录)
_API_PREFIX = {
    "anthropic-messages": "anthropic",
    "google-generative-ai": "gemini",
    # Responses 形态靠 litellm 的 **`openai/responses/` 前缀**触发(它拆成
    # provider=openai + `responses/<model>`,并把 mode 置为 responses,打 /v1/responses)。
    # 之前直写 "openai" 会被当普通 chat completions 打 /v1/chat/completions ——
    # opencode Zen 的 gpt-5.6-* 等模型要的就是 Responses 形态。
    "openai-responses": "openai/responses",
    "openai-completions": "openai",
}


def litellm_model_name(spec: ResolvedModel) -> str:
    """把 provider + api 映射为 litellm 的 model 字符串(不依赖 provider 名录)。"""
    prefix = _API_PREFIX.get(spec.api, "openai")
    return f"{prefix}/{spec.model}"


_USAGE_FALLBACK_KEYS = ("prompt_tokens", "completion_tokens", "total_tokens")


def usage_to_dict(usage: object) -> dict:
    """把 provider 的 usage 对象归一为纯 dict。

    必要性:litellm 返回的是 pydantic 对象。直接放进 `AgentEvent.data` 会让
    `json.dumps` 失败(SSE 与 `--mode json` 都要序列化它),也取不到字段。
    """
    if usage is None:
        return {}
    if isinstance(usage, dict):
        return usage
    for attr in ("model_dump", "dict"):        # pydantic v2 / v1
        dump = getattr(usage, attr, None)
        if callable(dump):
            with contextlib.suppress(Exception):
                data = dump()
                if isinstance(data, dict):
                    return data
    return {key: getattr(usage, key) for key in _USAGE_FALLBACK_KEYS
            if getattr(usage, key, None) is not None}


def merge_tool_call_delta(merged: dict[int, dict], tc: object) -> None:
    """把一片 `tool_call` 增量并入累加器(按 `index` 归并)。

    流式下工具调用是被拆开发来的:首片带 `id` + `name`,后续片只带 `arguments` 的碎片,
    而且多个并行调用会**交错的**发。因此必须按 index 归并、参数**拼接**。
    """
    idx = getattr(tc, "index", None)
    key = idx if isinstance(idx, int) else len(merged)
    slot = merged.setdefault(key, {"id": None, "name": "", "args": ""})
    tc_id = getattr(tc, "id", None)
    if tc_id:
        slot["id"] = tc_id
    fn = getattr(tc, "function", None)
    if fn is None:
        return
    name = getattr(fn, "name", None)
    if name:
        slot["name"] = name
    args = getattr(fn, "arguments", None)
    if args:
        slot["args"] = slot["args"] + args


def merged_tool_calls(merged: dict[int, dict]) -> list[ToolCallOut]:
    """把累加器收成 ToolCallOut 列表。

    无名片段(部分 provider 会发空壳)跳过;参数 JSON 坏了退化为 `{}`,
    而不是把整轮打挂——模型下一轮会看到 "未知参数" 并自行调整。
    """
    calls: list[ToolCallOut] = []
    for i, slot in sorted(merged.items()):
        if not slot["name"]:
            continue
        try:
            args = json.loads(slot["args"] or "{}")
        except json.JSONDecodeError:
            args = {}
        calls.append(ToolCallOut(id=slot["id"] or f"call_{i}", name=slot["name"], args=args))
    return calls


def provider_retry_params(retry: dict | None) -> dict:
    """`settings.json` 的 `retry.provider` → litellm 的**请求级**参数(对齐 pi 的形态)。

    pi 把超时与客户端重试放在 **provider/SDK 那一层**(`retry.provider.timeoutMs` /
    `maxRetries`),而不是套在整个回合外面 —— 一次慢请求只重试它自己,不会把整轮打成失败。
    qi 的 settings.json 与 pi 同名同形,所以直接读那两个键。

    未映射:pi 的 `maxRetryDelayMs`(litellm 没有对应参数)。
    """
    if not isinstance(retry, dict):
        return {}
    provider = retry.get("provider")
    if not isinstance(provider, dict):
        return {}
    out: dict = {}
    timeout_ms = provider.get("timeoutMs")
    if isinstance(timeout_ms, (int, float)) and not isinstance(timeout_ms, bool) and timeout_ms > 0:
        out["timeout"] = timeout_ms / 1000          # pi 用毫秒,litellm 用秒
    retries = provider.get("maxRetries")
    if isinstance(retries, int) and not isinstance(retries, bool) and retries >= 0:
        out["num_retries"] = retries
    return out


def _response_status_headers(resp: Any) -> tuple[int, dict[str, str]]:
    """从 litellm 的返回里尽最大努力取 HTTP 状态与响应头。

    litellm 与底层 httpx 响应的接缝各版本不同(`_response` / `response`),所以逐层
    `getattr` —— 取不到就给 `(0, {})`:通知型事件不该因拿不到元数据而报错。
    """
    raw = getattr(resp, "_response", None) or getattr(resp, "response", None)
    status = getattr(raw, "status_code", 0)
    try:
        headers = {str(k): str(v) for k, v in dict(getattr(raw, "headers", {}) or {}).items()}
    except Exception:  # noqa: BLE001 第三方对象的 headers 形状不定
        headers = {}
    return _as_int(status), headers


#: 惰性导入的 litellm 模块(首次导入几秒;见 `load_litellm`)。
_litellm: Any | None = None
_litellm_lock = threading.Lock()


def load_litellm() -> Any:
    """导入 litellm 并缓存结果。**同步**函数,调用方负责放到线程里。

    为什么必须离开事件循环:litellm 的 import 实测 3~15 秒(冷缓存/网络差时更久),
    而 `chat()` / `_open_stream()` 是 async 方法 —— 在里面直接 `import litellm` 会
    阻塞整个 TUI(按回车后界面完全不动,像是卡死)。

    缓存也顺带收窄了另一个坑:`litellm.acompletion` 把同步 `completion()` 丢进线程池,
    线程内部再创建 `OpenAIChatCompletion.async_streaming()` 协程交回事件循环。若取消
    恰好落在"线程还在 import/初始化"这一段,协程会在取消后才被创建、永远没人 await,
    解释器退出时就会报 `RuntimeWarning: ... was never awaited`。先把 import 做完再发
    请求之后,这段窗口只剩 provider 的同步准备,基本撞不上(极端情况由
    `qi_agent/__init__.py` 的窄范围警告过滤兜底)。
    """
    global _litellm
    module = _litellm
    if module is not None:
        return module
    with _litellm_lock:
        if _litellm is None:
            import litellm
            _litellm = litellm
        return _litellm


async def litellm_module() -> Any:
    """异步取 litellm:首次导入走后台线程,**永远不占事件循环**。"""
    module = _litellm
    if module is not None:
        return module
    return await asyncio.to_thread(load_litellm)


def _as_int(value: Any, default: int = 0) -> int:
    """把可能不是数字的值收成 int(取不到 HTTP 状态不该让事件派发抛错)。"""
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


class ProviderAuthError(RuntimeError):
    """凭证侧可解释的失败(密钥不像密钥 / 请求头装不下)。

    存在的理由:底层 litellm 把这种错误包成
    `InternalServerError: … 'ascii' codec can't encode …`,**看不出是 API key 的问题**。
    在请求前/请求时把它翻成一句直接指向凭证的话。
    """


class ProviderStreamError(RuntimeError):
    """上游的流**中途**断了(响应体不完整)。

    存在的理由:litellm 把它包成 `MidStreamFallbackError: … TransferEncodingError:
    Not enough data to satisfy transfer length header`,`字多但不告诉你怎么办`。
    这不是 qi 读得慢(也不是重试能修的):已经吐出的内容不能重放 —— 重试会把同一
    段话说两遍。所以只翻译、不重试,并把可选动作写进消息。
    """


def friendly_provider_error(exc: Exception) -> Exception:
    """把 provider 侧那句只有工程师看得懂的底层错误,翻成带下一步动作的。

    命中 `'ascii'/'latin-1' codec can't encode`:HTTP 头/URL 装不下这个值 —— 最常见的就是
    API key 里混入了非 ASCII 字符(把一段中文提示误粘贴进了密钥框)。

    命中 `Response payload is not completed` / `TransferEncodingError` /
    `MidStreamFallbackError`:上游流中途被掐断 —— 见 `ProviderStreamError`。
    这条**不降级、不换通道**:重试是 agent 级的事(`retry` 模块),在流式通道上重跑这一次
    调用 —— 与 pi 一致。provider 层只负责把话说清楚。
    """
    text = str(exc)
    if "'ascii' codec can't encode" in text or "'latin-1' codec can't encode" in text:
        return ProviderAuthError(
            "请求头里有非 ASCII 字符(HTTP 头只能是 ASCII)—— 最常见的是 **API key 里混入了"
            "中文/全角字符**(比如误把一段提示粘进了密钥框)。检查 `qi auth list`、对应的"
            "环境变量(如 `DEEPSEEK_API_KEY`)、以及 `models.json` 里的 `apiKey` 来源。")
    if ("Response payload is not completed" in text
            or "TransferEncodingError" in text
            or "MidStreamFallbackError" in text):
        head = text.splitlines()[0][:160] if text.splitlines() else text[:160]
        return ProviderStreamError(
            f"上游的流**中途断了**(响应体不完整)。原始错误:{head}\n"
            "已吐出的内容不会重放 —— qi 会**重跑这一次调用**(agent 级重试),重试成功时那"
            "一轮重新生成,所以不会出现两遍。看到这句话就是重试也尽了。\n"
            "可以:重发;调大 `settings.json` 的 `retry.maxRetries`(agent 级重试次数)"
            "或 `retry.provider.timeoutMs`;用 `QI_NO_STREAM=1` 重启从非流式开始;或者看看"
            "**委派**是不是同时开了太多条流(一次委派最多 4 个子运行并发)—— 网关/代理的"
            "连接数或限流常卡在这里。")
    return exc


class LiteLLMClient:
    """基于 litellm 的实现。spec 来自 resolve_model()(经 resolve_key 取 key)。"""

    def __init__(self, spec: ResolvedModel, auth_store: AuthStore | None = None,
                 thinking_level: str = "off", retry: dict | None = None,
                 thinking_budgets: dict[str, int] | None = None,
                 bus: Any = None, extension_ctx: Any = None, *,
                 stream: bool = True,
                 session_id_getter: Any = None):
        self.spec = spec
        #: 每次请求前取**当前会话 id** 的 getter(内置 provider 头用,如
        #: OpenCode 的 `x-opencode-session`)。构造时绑定会拿不到运行期换会话后
        #: 的值,所以必须是 getter —— 见 provider_headers.py。
        self._session_id_getter = session_id_getter
        #: 扩展事件总线 + ctx 工厂:provider 三件套事件(`before_provider_request` /
        #: `before_provider_headers` / `after_provider_response`)靠它们派发。
        #: 没给就是**完全不派发**(测试里的假客户端不需要)。
        self._bus = bus
        self._extension_ctx = extension_ctx
        # 请求级超时/重试:归 provider SDK,不归 agent loop(见 provider_retry_params)
        self._provider_retry = provider_retry_params(retry)
        self._resolved = resolve_key(spec.provider, spec.api_key_ref, auth_store or AuthStore())
        self.model_name = litellm_model_name(spec)
        self.thinking_level = normalize_thinking_level(thinking_level)
        #: `settings.thinkingBudgets`(按级别的 token 预算)—— 只对 Anthropic 形态生效
        self._thinking_budgets = dict(thinking_budgets or {})
        """思考级别(可在运行期改:TUI 的 shift+tab / `/thinking`)。"""
        # provider 明确拒过 reasoning_effort 后粘住这个事实,后续不再带(与 _no_usage_opt 同模式)
        self._no_reasoning_effort = False
        self.reasoning_dropped = False
        """曾因 provider 不接受而丢掉思考参数吗(供 UI 提示一次)。"""
        # 该 provider 是否已拒绝过 stream_options(见 astream 的容错 1)
        self._no_usage_opt = False
        # 流式是否已确认打不开(容错 2):钉住后不再每轮重试一次注定失败的请求
        self._stream_broken = False
        #: `stream=False`(`QI_NO_STREAM=1`)= **主动**放弃流式。与 `_stream_broken`
        #: 的区别:那个是“试过、打不开”,这个是“上游的流式通道不可信,别试”。见 `astream`。
        self._stream_enabled = stream

    @property
    def ready(self) -> bool:
        return self._resolved.ok

    @property
    def supports_image(self) -> bool:
        """这个模型的输入能不能带图(定义在 `ResolvedModel`,见 config.py)。

        第三方/测试替身的 spec 可能没有这个字段 —— 那种情况下按「不能」处理:
        发一张图给看不懂的模型会直接 400,一轮全挂;而文本只会少一只眼睛。
        """
        return bool(getattr(self.spec, "supports_image", False))

    # ── provider 事件的三个接线点 ──
    def _ctx(self) -> Any:
        return self._extension_ctx(None) if callable(self._extension_ctx) else None

    def _wants(self, event: str) -> bool:
        return self._bus is not None and self._ctx() is not None and self._bus.has(event)

    async def _prepare_request(self, kwargs: dict) -> dict:
        """`before_provider_request`:可**替换整个 payload**(pi 同义)。"""
        if not self._wants("before_provider_request"):
            return kwargs
        result = await self._bus.emit("before_provider_request",
                                      {"payload": kwargs}, ctx=self._ctx())
        replaced = result.payload.get("payload")
        return replaced if isinstance(replaced, dict) else kwargs

    def _config_headers(self) -> dict[str, str]:
        """配置层请求头(provider < 模型,已在 `resolve_model` 合并)。

        值语法与 apiKey 相同(字面量 / `$ENV` / `!command`),**每次请求前**解析 ——
        这样 `!command` 可以是轮换密钥的脚本。解析不了就报错,且**绝不把值打出去**
        (与 `_resolve_key` 不泄漏 key 的理由相同)。
        """
        raw = self.spec.headers or {}
        if not raw:
            return {}
        headers: dict[str, str] = {}
        for name, value in raw.items():
            if not name or any(ch.isspace() or ch in ":" for ch in name):
                raise ProviderAuthError(
                    f"{self.spec.provider} 的 header 名不合法: {name!r}(请改 models.json)")
            resolved = resolve_value(str(value))
            if resolved is None:
                raise ProviderAuthError(
                    f"{self.spec.provider} 的 header '{name}' 无法解析"
                    "(值支持 字面量 / $ENV / !command,见 docs/models.md)。")
            try:
                resolved.encode("latin-1")
            except UnicodeEncodeError:
                raise ProviderAuthError(
                    f"{self.spec.provider} 的 header '{name}' 含非 ASCII 字符(HTTP 头只许"
                    " latin-1)—— 值多半是误粘贴的文本。") from None
            headers[name] = resolved
        return headers

    async def _prepare_headers(self, kwargs: dict) -> dict:
        """内置头 → 配置头(provider < 模型)→ `before_provider_headers` 事件。

        事件 handler **原地改** `headers`(值是 None 则删掉)—— 它看到的是已经合好的
        完整 dict,所以扩展连内置的 session 头也能覆盖。没有事件时纯合并,不发请求。
        """
        config_headers = self._config_headers()          # 解析失败在这里抛(请求前)
        session_id = self._session_id_getter() if self._session_id_getter else None
        headers = merge_headers(kwargs.get("extra_headers"),      # 调用方已给的先留着
                                builtin_provider_headers(self.spec, session_id),
                                config_headers)
        if self._wants("before_provider_headers"):
            result = await self._bus.emit("before_provider_headers",
                                          {"headers": headers}, ctx=self._ctx())
            patched = result.payload.get("headers")
            if isinstance(patched, dict):
                headers = {k: v for k, v in patched.items() if v is not None}
        if headers:
            kwargs["extra_headers"] = headers
        else:
            kwargs.pop("extra_headers", None)
        return kwargs

    async def _after_response(self, resp: Any) -> None:
        """`after_provider_response`:拿到响应但还没消费流时通知。"""
        if not self._wants("after_provider_response"):
            return
        status, headers = _response_status_headers(resp)
        await self._bus.emit("after_provider_response",
                             {"status": status, "headers": headers}, ctx=self._ctx())

    def _base_kwargs(self, messages: list[ChatMessage], tools: list[dict] | None,
                     temperature: float | None) -> dict:
        """chat 与 astream 共用的请求参数(避免两处漂移)。"""
        if self._resolved.problem:
            # 在发请求**之前**就报 —— 否则要拖到 litellm 拼 `Authorization: Bearer …`
            # 时以 `'ascii' codec can't encode` 暴露,看不出是 key 的问题。
            raise ProviderAuthError(
                f"{self.spec.provider} 的 API key {self._resolved.problem}"
                f"(来源:{self._resolved.source})。HTTP 头只能是 ASCII,这个值发不出去 —— "
                f"重新登录(如 `qi auth login {self.spec.provider}`)或修正该来源。")
        kwargs: dict = {
            "model": self.model_name,
            # 多模态:图块在这里投影成 OpenAI 的 `image_url`(tool 角色带图会拆成 tool+user)。
            # 能力闸门用的是**这个模型声明的** `input` —— 不看图就只发占位文本,不发图等 400。
            "messages": build_provider_messages(
                messages, supports_image=self.supports_image),
        }
        if tools:
            kwargs["tools"] = tools
        if self._resolved.key:
            kwargs["api_key"] = self._resolved.key
        if self.spec.base_url:
            kwargs["api_base"] = self.spec.base_url
        if self.spec.max_tokens:
            kwargs["max_tokens"] = self.spec.max_tokens
        if temperature is not None:
            kwargs["temperature"] = temperature
        kwargs.update(self._provider_retry)         # timeout / num_retries(若配了)
        kwargs.update(self._reasoning_params())
        return kwargs

    def _reasoning_params(self) -> dict:
        """思考参数:只有模型声明 reasoning、级别非 off、且 provider 没拒过时才带。

        **Anthropic 形态**额外带 `thinking: {type, budget_tokens}`(pi 的 `thinkingBudgets`)。
        pi 对它分三路:Anthropic / Google / Bedrock **原生**用,OpenAI 兼容形态**只在**模型配了
        `compat.thinkingTokenBudgetField`(指定"预算写进哪个请求字段")时才用。qi 只做**原生那一路**
        (litellm 在 Anthropic 形态上有对应参数);OpenAI 兼容那半不做 —— qi 没有 compat 层,
        而加那层是独立的一件事(见 design/pi-alignment.md)。
        """
        if self.thinking_level == THINKING_LEVEL_DEFAULT:
            return {}
        effort = _EFFORT_MAP.get(self.thinking_level)
        if not (effort and self.spec.reasoning and not self._no_reasoning_effort):
            return {}
        params: dict = {"reasoning_effort": effort}
        budget = self._thinking_budget()
        if budget is not None:
            params["thinking"] = {"type": "enabled", "budget_tokens": budget}
        return params

    def _thinking_budget(self) -> int | None:
        """`settings.thinkingBudgets[当前级别]` → 要带的预算;不带则 None。

        三条规矩:

        * **只对 Anthropic 形态**(其余形态 litellm 没有统一参数);
        * **没配就不带** —— 不改变默认行为(pi 另有内置默认表,qi 刻不抄:那会让每个
          Anthropic 请求都凭空带上预算);
        * **钳制:至少留 1024 token 给答案** —— pi 的原话是 "clamped so at least 1024 tokens
          remain for the answer"。
        """
        if self.spec.api != "anthropic-messages":
            return None
        raw = self._thinking_budgets.get(self.thinking_level)
        if not isinstance(raw, int) or raw <= 0:
            return None
        if self.spec.max_tokens:
            return max(1024, min(raw, self.spec.max_tokens - 1024))
        return raw

    def _consider_reasoning_rejection(self, exc: BaseException, *, sent: bool) -> bool:
        """看这次失败是不是「provider 不接受 reasoning_effort」;是则降级并返回 True。

        真实场景:自建 LiteLLM 代理默认 `drop_params` 会把未知参数丢掉并**直接报错**。
        用户只是想调思考级别,不应该因此整轮失败——所以丢掉参数重试一次并记下来。

        `sent` = **这次请求**到底有没有带 `reasoning_effort`。判据必须用它,不能用共享的
        粘性标志:同一个 client 上并发的两个调用(主流式 + `titling.suggest_title`)会同时
        撞上这条参数拒绝,谁先置位标志,另一个就永远拿不到重试 —— 而它自己的请求体里
        确实带着那个参数(实测症状:会话首轮可能没有标题,第二轮才有)。
        """
        if not sent or "reasoning_effort" not in str(exc):
            return False
        self._no_reasoning_effort = True
        self.reasoning_dropped = True
        return True

    async def chat(self, messages: list[ChatMessage], tools: list[dict] | None = None,
                   temperature: float | None = None) -> ChatResponse:
        litellm = await litellm_module()

        kwargs = await self._prepare_headers(
            await self._prepare_request(self._base_kwargs(messages, tools, temperature)))
        sent_effort = "reasoning_effort" in kwargs   # 「这次请求带没带」——见判定函数
        try:
            resp = await litellm.acompletion(**kwargs)
        except Exception as exc:
            if not self._consider_reasoning_rejection(exc, sent=sent_effort):
                raise friendly_provider_error(exc) from exc
            # 去掉 reasoning_effort 重试一次(用户只想调级别,不该因此整轮失败)
            kwargs = await self._prepare_headers(
                await self._prepare_request(self._base_kwargs(messages, tools, temperature)))
            resp = await litellm.acompletion(**kwargs)
        await self._after_response(resp)
        # litellm 的返回类型是 "流式包装器 | 补全对象" 的联合,
        # 这里只走非流式分支,按实际形状收窄。
        msg = cast(Any, resp).choices[0].message
        text = msg.content or ""
        if isinstance(text, list):  # 多模态块:取文本
            text = "".join(p.get("text", "") for p in text if isinstance(p, dict))
        tool_calls = []
        for tc in msg.tool_calls or []:
            fn = getattr(tc, "function", None)   # 自定义工具调用无 function,跳过
            if fn is None:
                continue
            try:
                args = json.loads(fn.arguments or "{}")
            except json.JSONDecodeError:
                args = {}
            tool_calls.append(ToolCallOut(id=tc.id or f"call_{len(tool_calls)}",
                                          name=fn.name, args=args))
        return ChatResponse(text=text or "", tool_calls=tool_calls,
                            usage=usage_to_dict(getattr(resp, "usage", None)),
                            reasoning=reasoning_text_of(msg))

    async def _stream_kwargs(self, messages: list[ChatMessage], tools: list[dict] | None,
                             temperature: float | None, with_usage: bool) -> dict:
        """拼好一次流式请求的参数。

        与“开流”分成两步(`_open_stream` 只收 kwargs),是为了让调用方在异常处理里能
        判“**这次**请求到底带了什么”——见 `_consider_reasoning_rejection` 的 `sent`。
        """
        kwargs = await self._prepare_headers(
            await self._prepare_request(self._base_kwargs(messages, tools, temperature)))
        kwargs["stream"] = True
        if with_usage:
            kwargs["stream_options"] = {"include_usage": True}
        return kwargs

    async def _open_stream(self, kwargs: dict) -> AsyncIterator[Any]:
        """按**已经拼好**的参数开流(拼参数见 `_stream_kwargs`)。"""
        litellm = await litellm_module()

        # litellm 的返回类型是 "流式包装器 | 补全对象" 的联合:这里只走流式分支,
        # 按实际形状收窄(与 chat() 的处理对称)。
        stream = cast(AsyncIterator[Any], await litellm.acompletion(**kwargs))
        await self._after_response(stream)
        return stream

    async def _open_stream_with_fallbacks(self, messages: list[ChatMessage],
                                          tools: list[dict] | None,
                                          temperature: float | None) -> AsyncIterator[Any] | None:
        """开流,依次容忍两种“参数不被接受”:reasoning_effort → stream_options。

        顺序上先处理 reasoning(它是我们主动加的可选参数),再处理 usage 选项;
        两次都失败就返回 None,交给上层退回非流式。
        """
        for _ in range(3):
            with_usage = not self._no_usage_opt
            kwargs = await self._stream_kwargs(messages, tools, temperature, with_usage)
            try:
                return await self._open_stream(kwargs)
            except Exception as exc:  # noqa: BLE001 打开流失败:逐项降级
                friendly = friendly_provider_error(exc)
                if isinstance(friendly, ProviderAuthError):
                    raise friendly from exc      # 凭证问题不该被当成“参数不被接受”吞掉
                if self._consider_reasoning_rejection(
                        exc, sent="reasoning_effort" in kwargs):
                    continue
                if with_usage:
                    self._no_usage_opt = True     # 某些 provider 不认 stream_options
                    continue
                return None
        return None

    async def astream(self, messages: list[ChatMessage], tools: list[dict] | None = None,
                      temperature: float | None = None) -> AsyncIterator[LLMDelta]:
        """litellm 流式:逐块 yield 文本,最后 yield 合并好的 tool_calls 与 usage。

        两处容错(均为**粘性**的,不会每轮重试):
          1. `stream_options.include_usage` 不被某些 provider 接受 → 去掉该参数重试一次。
             不加这个,流式下拿不到 usage,成本/token 显示会长期为空。
          2. 流式本身打不开(网关/代理不支持)→ 永久退回非流式,整段文本作为单块发出。
             消费者形状不变,只是不再逐字。

        限制(写明白而不是假装支持):若流**已吐出部分文本后**才失败,不重试、直接抛出——
        重试会导致文本重复。这种情况需上层处理(Web 层应转成 error 帧)。

        还有一处是**配置**:`QI_NO_STREAM=1`(建客户端时 `stream=False`)压根不走流式 ——
        上游的流式通道持续截断响应体时的活路(见 `friendly_provider_error`)。
        """
        if self._stream_broken or not self._stream_enabled:
            async for delta in chat_as_stream(self, messages, tools, temperature):
                yield delta
            return

        stream: AsyncIterator[Any] | None = await self._open_stream_with_fallbacks(
            messages, tools, temperature)
        if stream is None:
            self._stream_broken = True
            async for delta in chat_as_stream(self, messages, tools, temperature):
                yield delta
            return

        merged: dict[int, dict] = {}
        usage: dict = {}
        content_seen = False        # 文本或思考已吐出:此时失败不能重试(会重复输出)
        try:
            async for chunk in stream:
                got = usage_to_dict(getattr(chunk, "usage", None))
                if got:
                    usage = got                      # 末块带 usage(已请求 include_usage)
                choices = getattr(chunk, "choices", None) or []
                if not choices:
                    continue
                delta_obj = getattr(choices[0], "delta", None)
                if delta_obj is None:
                    continue
                text = getattr(delta_obj, "content", "") or ""
                if isinstance(text, list):           # 多模态块:取文本
                    text = "".join(p.get("text", "") for p in text if isinstance(p, dict))
                reasoning = reasoning_text_of(delta_obj)
                if reasoning:
                    content_seen = True
                    yield LLMDelta(reasoning=reasoning)
                if text:
                    content_seen = True
                    yield LLMDelta(text=text)
                for tc in getattr(delta_obj, "tool_calls", None) or []:
                    merge_tool_call_delta(merged, tc)
        except Exception as exc:
            # 首片就失败 → 可安全降级;已吐过字/思考 → 不能在本层重试(会与已发出的文本叠)
            if content_seen:
                # 既不重试也不换通道:重试是 agent 级的事(`retry` 模块在 runner 里重跑这一次
                # 调用,并让消费者丢弃半截输出)。在这里换非流式会把“通道”变成隐式状态 ——
                # 用户只会看到“突然不逐字了”,却不知道为什么(pi 也不这么做)。
                raise friendly_provider_error(exc) from exc
            self._stream_broken = True
            async for delta in chat_as_stream(self, messages, tools, temperature):
                yield delta
            return
        yield LLMDelta(finished=True, tool_calls=merged_tool_calls(merged), usage=usage)


def chat_message_from_dict(d: dict) -> ChatMessage:
    """从会话 JSONL 反序列化(与 `ChatMessage.to_dict` 对应)。

    `content` **原样保留**:多模态消息的 content 是块数组,`str(...)` 会把它变成
    `"[{'type': 'image'...}]"` 这种没人认得的东西 —— 图就静默丢了。
    旧会话里 content 全是字符串,过了这里也不变。
    """
    content = d.get("content", "")
    if not isinstance(content, (str, list)):
        content = "" if content is None else str(content)
    msg = ChatMessage(role=str(d.get("role", "user")), content=content)
    if d.get("tool_call_id"):
        msg.tool_call_id = d["tool_call_id"]
    for tc in d.get("tool_calls") or []:
        fn = tc.get("function", {}) if isinstance(tc, dict) else {}
        try:
            args = json.loads(fn.get("arguments") or "{}")
        except json.JSONDecodeError:
            args = {}
        msg.tool_calls.append(ToolCallOut(
            id=tc.get("id", "call"), name=fn.get("name", "?"), args=args))
    return msg
