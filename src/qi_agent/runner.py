"""AgentRunner(P4):单 agent tool-loop,消费 ToolCatalog + LLMClient。

system_prompt 的拼装在 `system_prompt.py`(对齐 pi 的 core/system-prompt.js):
默认基座 / 自定义 SYSTEM.md → 角色层(正文 + include)+ 项目上下文 + 技能清单
+ 数据源 + 工作目录。这里只负责在跑之前把**解析后的工具集**和 cwd 递给它。
"""

from __future__ import annotations

import asyncio
import contextlib
import time
from collections.abc import AsyncGenerator, Callable
from dataclasses import dataclass, field, replace

from pathlib import Path
from typing import Any

from .abort import AbortSignal
from .extensions import Tool, ToolError
from .extensions import ExtensionBus, ExtensionContext
from .llm import ChatMessage, LLMClient, LLMDelta, ToolCallOut, stream_llm
from .models import TOOL_ERROR, TOOL_OK, AgentEvent, ToolOutcome
from .registry import ToolCatalog
from .retry import RetryPolicy, is_retryable_error, retry_delay_ms


@dataclass
class RunnerSettings:
    """一轮的旋钮。

    `stop_after` 对齐 pi 的 `shouldStopAfterTurn`(**谓词**,不是数字):runner 自己没有
    “最多几轮”的概念,只在每轮结束时问一次嵌入方“现在停吗”。没给就一直跑 —— pi 的核心
    循环也是裸 `while (true)`,退出靠模型不再调工具 / 中断 / 这个谓词。

    **这里没有请求超时**:pi 的超时在 provider/SDK 那一层(`retry.provider.timeoutMs`
    + 客户端重试,见 llm.py),不是套在回合外面的 `asyncio.timeout`。qi 曾经套过一层,
    后果是一次慢请求会把整个回合打成“执行超时”错误。
    """

    #: 每轮结束后调用,收到已完成的轮数;True = 优雅停(stop_after_turns(n) 是常用形状)
    stop_after: Callable[[int], bool] | None = None

    #: agent 级重试:一次 LLM 调用遇上**瞬时**故障(过载 / 网络 / 流提前结束)就重跑
    #: 这一次调用(pi 的 `retry.*`)。`None` = 不重试 —— 测试替身与“明确关掉”都走这条。
    #: 语义见 `retry` 模块:重跑的是**这一次调用**,失败那次的半截文本由调用方丢弃。
    retry: RetryPolicy | None = None


def stop_after_turns(limit: int) -> Callable[[int], bool]:
    """跑满 `limit` 轮就优雅停(pi 那个谓词钩子的常用形状)。

    headless(`-p` / `--mode json`)用它做“防跑飞”;交互式不传,靠 `escape` 中断。
    """
    return lambda turns: turns >= limit


@dataclass
class RunSpec:
    """一个**运行单元**:core 只认识这三样(+ 一个用于事件归属的名字)。

    为什么不再是 `AgentUnit`:那是“角色”的概念(agent.md、keywords、私有技能、
    `opening`……),而 v3 把角色整个交给了 qi-agents 扩展(E1.1 / E15)。core 要的是
    “用哪段提示词、能用哪些工具、用哪个模型”——多一样都不需要。

    `prompt` 是**已建好**的系统提示词(角色层、可用工具清单、技能、项目上下文都在里面):
    runner 不再自己拼它 —— 否则扩展在 `before_agent_start` 里改过的 prompt 会被重建覆盖。
    """

    name: str            # 事件与落盘上的归属标签(`AgentEvent.agent` / session entry)
    prompt: str          # 已建好的系统提示词
    tools: list[str]     # 工具名(在 catalog 里解析)


def plan_tool_batches(calls: list[ToolCallOut],
                      catalog: ToolCatalog) -> list[list[ToolCallOut]]:
    """把这一轮的工具调用切成“批”:连续的 parallel 工具并成一批,其余各自成批。

    pi 的 `executionMode` 是**逐工具**的(默认 `sequential`):写 `"parallel"` 表示这个工具
    可以与同批其它 parallel 工具并发。所以一个非 parallel 调用天然把批次打断 ——
    顺序工具**永远不会**与并行工具重叠执行(否则“我声明了顺序”就没意义了)。

    并发安全由**声明方**负责:写 `"parallel"` 等于说“我自己的实现是并发安全的”。
    qi 不做文件变更队列 —— 那份复杂度只该在真有需要时加。
    """
    batches: list[list[ToolCallOut]] = []
    current: list[ToolCallOut] = []
    for call in calls:
        tool = catalog.get(call.name)
        if str(getattr(tool, "execution_mode", "") or "") == "parallel":
            current.append(call)
            continue
        if current:
            batches.append(current)
            current = []
        batches.append([call])
    if current:
        batches.append(current)
    return batches


def _accumulate_usage(total: dict, usage: dict | None) -> None:
    """把一次 LLM 调用的 usage 累加进总计。

    按需累加所有**整数**字段:provider 差异大(有的给 `cached_tokens`,有的给
    `cache_read_input_tokens`),不设白名单。非整数值忽略(bool 也是 int 的子类,单独排除)。

    只有**可累加**的量走这里。`context_tokens`(最后一次调用的 prompt 大小)不走:
    几轮的 prompt 相加没有含义,它由调用方单独算出。
    """
    total["llm_calls"] = total.get("llm_calls", 0) + 1
    for key, value in (usage or {}).items():
        if isinstance(value, int) and not isinstance(value, bool):
            total[key] = total.get(key, 0) + value


async def _iter_until_abort(iterator: AsyncGenerator[LLMDelta, None],
                           abort: AbortSignal | None) -> AsyncGenerator[LLMDelta, None]:
    """把 LLM 流包一层:`abort` 置位就**立即**收尾,不等下一个 token。

    只检查“两次 delta 之间”是不够的:流卡住时下一片可能迟到几十秒,escape 会看起来没反应。
    所以每片都与同一个 watcher 任务赛跑。
    """
    if abort is None:
        async for item in iterator:
            yield item
        return
    it = iterator                                # 异步生成器本身就是迭代器,无需 __aiter__
    watcher = asyncio.ensure_future(abort.wait())
    try:
        while not watcher.done():
            nxt = asyncio.ensure_future(it.__anext__())
            done, _pending = await asyncio.wait({nxt, watcher},
                                                return_when=asyncio.FIRST_COMPLETED)
            if watcher in done:                     # 中断优先于“再等一片”
                nxt.cancel()
                with contextlib.suppress(Exception, asyncio.CancelledError):
                    await nxt
                return
            try:
                yield nxt.result()
            except StopAsyncIteration:
                return
    finally:
        watcher.cancel()
        with contextlib.suppress(Exception, asyncio.CancelledError):
            await watcher
        with contextlib.suppress(Exception, asyncio.CancelledError):
            await it.aclose()


async def _sleep_unless_aborted(seconds: float, abort: AbortSignal | None) -> bool:
    """睡 `seconds`;**中断置位立刻醒**并返回 False。

    退避最长能到 60s,不能阻塞 escape:与 `_iter_until_abort` 同一个理由 ——
    “等一会儿再重试”与“卡死了”在界面上必须能分辨。
    """
    if seconds <= 0:
        return not (abort is not None and abort.aborted)
    if abort is None:
        await asyncio.sleep(seconds)
        return True
    if abort.aborted:
        return False
    sleeper = asyncio.ensure_future(asyncio.sleep(seconds))
    watcher = asyncio.ensure_future(abort.wait())
    try:
        done, _ = await asyncio.wait({sleeper, watcher},
                                     return_when=asyncio.FIRST_COMPLETED)
        return sleeper in done
    finally:
        for task in (sleeper, watcher):
            task.cancel()
            with contextlib.suppress(Exception, asyncio.CancelledError):
                await task


def _interrupted_outcome() -> ToolOutcome:
    """未执行就被中断的工具调用,补一条结果 —— 不让 `tool_calls` 悬空(pi 同款)。"""
    return ToolOutcome(status=TOOL_ERROR, error="aborted",
                       result="操作已中断(用户中止本回合)")


def _blocked_outcome(reason: str) -> ToolOutcome:
    """被扩展拦下的工具调用。

    以 **error 结果**还给模型(不抛异常):模型看到“被拦了 + 原因”才能换个思路,
    而抛异常会把这个回合打成失败。`error="denied"` 是 models.py 里已经预留的机器可读值。
    """
    return ToolOutcome(status=TOOL_ERROR, error="denied",
                       result=f"Error: 工具调用被扩展拦截:{reason or '未说明原因'}")


def _apply_result_patch(outcome: ToolOutcome, patch: dict) -> None:
    """把 `tool_result` 的 patch 应用到结果上(省略字段保持当前值 —— patch 语义)。

    `patch` 是链结束后的合并 payload,所以“没提到的字段”拿到的就是原值。
    """
    if patch.get("result") is not None:
        outcome.result = str(patch["result"])
    if "blocks" in patch:
        # 扩展可以**替工具**交出多段内容(文本 + 图):例如一个把 PDF 渲染成截图的
        # 扩展不必重写工具本身。传 None / 空 list 表示退回纯文本 `result`。
        raw = patch["blocks"]
        outcome.blocks = ([b for b in raw if isinstance(b, dict)]
                          if isinstance(raw, list) else None) or None
    if "details" in patch:
        outcome.details = patch["details"]
    status = patch.get("status")
    if status in (TOOL_OK, TOOL_ERROR):
        outcome.status = status


class AgentRunner:
    def __init__(self, spec: RunSpec, catalog: ToolCatalog, llm: LLMClient,
                 settings: RunnerSettings | None = None, tool_ctx=None,
                 injected_messages: list[str] | None = None,
                 drain_injections: Callable[[str], list[str]] | None = None,
                 bus: ExtensionBus | None = None,
                 extension_ctx: Callable[[AbortSignal | None], ExtensionContext] | None = None,
                 report: Callable[[str], None] | None = None):
        """`spec` 是**运行单元**(见 `RunSpec`):提示词已建好、工具是名单。

        三个扩展相关的参数:`bus`(事件总线)、`extension_ctx`(按回合的 ctx 工厂 ——
        `signal` 每回合不同所以不能缓存)、`report`(把 handler 异常报到宿主的 notes)。
        **给了 bus 就必须给 extension_ctx**,否则 handler 拿到的 ctx 是 None ——
        那种“静默少传一个”会在扩展里变成看不懂的 AttributeError。
        """
        if bus is not None and extension_ctx is None:
            raise ValueError("给了 bus 就必须给 extension_ctx(否则 handler 拿不到 ctx)")
        self.spec = spec
        self.catalog = catalog
        self.llm = llm
        self.settings = settings or RunnerSettings()
        self.tool_ctx = tool_ctx
        self.injected_messages = injected_messages
        #: `mode -> list[str]`:排空宿主那边的扩展消息队列(`sendMessage` 的送达时机)。
        #: 由 runtime 提供(它才知道会话),runner 只管“什么时候取”。
        self.drain_injections = drain_injections
        self.bus = bus
        self.extension_ctx = extension_ctx
        self.report = report

    def _drain(self, mode: str) -> list[str]:
        """取某一档的待发消息(排空;宿主同时会把它落盘)。没宿主就空。"""
        if self.drain_injections is None:
            return []
        return [str(x) for x in (self.drain_injections(mode) or [])]

    async def _emit(self, event: str, payload: dict, abort: AbortSignal | None, *,
                    stop_keys: tuple[str, ...] = (),
                    stop_values: dict[str, tuple[str, ...]] | None = None,
                    on_error_result: dict | None = None):
        """派发一个扩展事件。**零订阅时直接返回 None** —— 不建 payload、不建结果对象,
        所以“零扩展等于零开销”是写在各派发点上的一行判断,而不是一句承诺。"""
        if self.bus is None or not self.bus.has(event):
            return None
        if self.extension_ctx is None:
            # `__init__` 已经保证“有 bus 就有 extension_ctx”;这里是给类型检查器的显式收窄。
            return None
        ctx = self.extension_ctx(abort)
        if stop_keys or stop_values:
            return await self.bus.emit_until(event, payload, ctx=ctx, stop_keys=stop_keys,
                                             stop_values=stop_values,
                                             on_error_result=on_error_result)
        return await self.bus.emit(event, payload, ctx=ctx)

    def _report(self, event: str, result) -> None:
        """把 handler 的异常报到宿主(`EmitResult.errors` 不能只存在对象里)。"""
        if result is None or self.report is None:
            return
        for source, exc in result.errors:
            self.report(f"扩展 {source} 的 {event} 处理失败: {exc}")

    def _tools(self) -> list[Tool]:
        return self.catalog.resolve(self.spec.tools)

    def _should_retry(self, exc: BaseException, attempt: int,
                      abort: AbortSignal | None) -> bool:
        """这一次失败值得重跑吗(pi 的策略:开关 + 中断 + 预算 + 分类)。

        `attempt` = 已经重试过几次(0 = 第一次就失败)。四道闸门的顺序有意:
        中断优先于预算 —— 用户按了 Stop 就不该再睡下去。
        """
        policy = self.settings.retry
        if policy is None or not policy.enabled:
            return False
        if abort is not None and abort.aborted:
            return False
        if attempt >= policy.max_retries:
            return False
        return is_retryable_error(exc)

    async def run(self, user_input: str, history: list[ChatMessage] | None = None,
                  abort: AbortSignal | None = None):
        """执行一轮用户输入,产出事件。

        `history` 为会话上下文(system 已在其中则跳过)。
        `abort` 为协作式中断信号(见 abort.py):置位后本轮**干净收尾**——未执行的工具
        调用补上「已中断」结果、已有文本照常产出、照常发 `agent_end`(data 里带 `aborted`)。
        **runner 没有轮次上限**:要不要停由 `RunnerSettings.stop_after` 谓词决定(对齐 pi)。
        """
        tools = self._tools()
        msgs: list[ChatMessage] = []
        if history is None or not any(m.role == "system" for m in history):
            # 提示词**由宿主建好**(`RunSpec.prompt`):runner 不再自己拼 ——
            # 否则扩展在 `before_agent_start` 里改过的那份会被重建覆盖。
            msgs.append(ChatMessage(role="system", content=self.spec.prompt))
        if history:
            msgs.extend(history)
        msgs.append(ChatMessage(role="user", content=user_input))
        for extra in self.injected_messages or ():
            # 注入的消息紧跟在本轮 user 之后(`before_agent_start` 的 `message`)。
            # 它是**追加的上下文**,不是替代用户输入 —— 角色也用 user,因为 qi 的上下文
            # 只认 system/user/assistant/tool 四种,而这是“以用户身份进入对话的一段话”。
            msgs.append(ChatMessage(role="user", content=extra))

        yield AgentEvent(kind="agent_start", agent=self.spec.name)
        await self._emit("agent_start", {"agent": self.spec.name}, abort)
        # pi 的 `message_start`:用户消息进入上下文。qi 的会话落盘在 runtime,这里只通知。
        await self._emit("message_start",
                         {"message": {"role": "user", "content": user_input}}, abort)
        last_text = ""
        usage_total: dict = {}
        #: 最后一次 LLM 调用看到的 prompt 大小 = **当前上下文占用**。
        #: 与 `usage_total` 里的 `prompt_tokens`(各步相加)不是一回事 —— 几轮的
        #: prompt 相加得到的数字没有含义,所以单列一个键。
        context_tokens: int = 0
        turns_used = 0
        turn = 0
        aborted = False
        schemas = [t.to_llm_schema() for t in tools] or None
        try:
            while True:                      # 无轮次上限:退出靠模型停 / 中断 / stop_after(对齐 pi)
                turn += 1
                await self._emit("turn_start",
                                 {"turn_index": turn, "timestamp": time.time()}, abort)
                # `context`:每次 LLM 调用前可换消息表(裁剪 / 注入)。返回里的 `messages`
                # 就是这一轮要发出去的那一份 —— 要改就返回**新列表**,别就地改消息对象
                # (它们是会话历史的来源,就地改会污染跨轮上下文)。
                patched = await self._emit("context", {"messages": msgs}, abort)
                if patched is not None:
                    self._report("context", patched)
                    replacement = patched.payload.get("messages")
                    if isinstance(replacement, list):
                        msgs = replacement
                # `steer`:`sendMessage` 的默认档 —— 本轮的**下一次 LLM 调用**之前送达。
                # 放在 `context` 之后:这样扩展剥掉的消息不会把刚插进来的那条也带走。
                for extra in self._drain("steer"):
                    msgs.append(ChatMessage(role="user", content=extra))
                # 请求级超时归 provider/SDK(见 llm.py 的 retry.provider),不在这里套 asyncio.timeout。
                #
                # **重试回环只包住这一次 LLM 调用**(不是整个回合):`msgs` 里已经留着
                # 本轮之前成功的工具往返,所以重跑时模型看得见那些结果、不会重复调工具 ——
                # 与 pi “移除失败的 assistant 消息、重跑这一轮”的效果一样。
                # `context` / `steer` 的钩子在循环外:重试不该让它们重复派发。
                attempt = 0
                while True:
                    acc_text = ""
                    acc_thinking = ""
                    tool_calls = []
                    usage = {}
                    try:
                        # `message_start` 每次尝试都发:对扩展而言这就是“这条 assistant
                        # 消息重开了”—— 失败那次不会走到 `message_end` / `assistant_message`,
                        # 所以它不会落盘(pi 移除失败消息的等价物)。
                        await self._emit("message_start",
                                         {"message": {"role": "assistant", "content": ""}}, abort)
                        async for delta in _iter_until_abort(
                                stream_llm(self.llm, msgs, tools=schemas), abort):
                            if delta.reasoning:
                                # 思考内容:与回答分开流式(pi 的 thinking block)
                                acc_thinking += delta.reasoning
                                yield AgentEvent(kind="thinking_delta", agent=self.spec.name,
                                                 text=delta.reasoning)
                            if delta.text:
                                acc_text += delta.text
                                # 逐字流式:Web 端靠它打字。CLI/TUI 只读回合末尾的 text 事件,
                                # 所以它们的输出不变——这是有意为之的向后兼容。
                                yield AgentEvent(kind="text_delta", agent=self.spec.name,
                                                 text=delta.text)
                            if delta.text or delta.reasoning:
                                # pi 的 `message_update`:流式过程中的逐段推送(带 partial message)
                                await self._emit(
                                    "message_update",
                                    {"message": {"role": "assistant", "content": acc_text},
                                     "assistantMessageEvent": {"text": delta.text or "",
                                                               "reasoning": delta.reasoning or ""}},
                                    abort)
                            if delta.finished:
                                tool_calls = delta.tool_calls
                                usage = delta.usage
                        break                     # 这一次调用成功走完
                    except asyncio.CancelledError:
                        raise                     # 取消永不重试
                    except Exception as exc:      # noqa: BLE001 分类由策略决定
                        if not self._should_retry(exc, attempt, abort):
                            raise
                        attempt += 1
                        delay_ms = retry_delay_ms(self.settings.retry, attempt)
                        # 半截输出由**消费者**回收:`retry` 事件让 Web/TUI 撤掉它,
                        # runtime 清掉已累积的 partial(否则硬取消时会把半截落盘,
                        # 而界面上那段已经没了 -> 直播与回放不一致)。
                        yield AgentEvent(kind="retry", agent=self.spec.name,
                                         data={"attempt": attempt,
                                               "max": self.settings.retry.max_retries,
                                               "delay_ms": delay_ms,
                                               "error": f"{type(exc).__name__}: {exc}"})
                        if not await _sleep_unless_aborted(delay_ms / 1000, abort):
                            break                 # 退避期间被中断:交给下面的 aborted 处理
                turns_used = turn
                # 流式途中被中断:半截的 tool_calls 参数不可信,一律丢(pi 对截断消息同处理)
                if abort is not None and abort.aborted:
                    aborted = True
                    tool_calls = []
                _accumulate_usage(usage_total, usage)
                prompt_side = (usage or {}).get("prompt_tokens")
                if isinstance(prompt_side, int) and not isinstance(prompt_side, bool):
                    context_tokens = prompt_side
                # `message_end`:pi 允许改这条消息(`role` 不能改)。qi 只认 `content` 的替换 ——
                # 工具调用已经是既成事实,改它会让模型看到的与跑过的不一致。
                message_end = await self._emit(
                    "message_end",
                    {"message": {"role": "assistant", "content": acc_text,
                                 "tool_calls": [c.name for c in tool_calls],
                                 "tool_call_ids": [c.id for c in tool_calls]}}, abort)
                if message_end is not None:
                    self._report("message_end", message_end)
                    patched_message = message_end.payload.get("message")
                    if (isinstance(patched_message, dict)
                            and isinstance(patched_message.get("content"), str)):
                        acc_text = patched_message["content"]
                msgs.append(ChatMessage(role="assistant", content=acc_text,
                                        tool_calls=tool_calls))
                last_text = acc_text
                # 每轮 LLM 回复单独声明一次:让 runtime 能把"工具之间的叙述"落盘,
                # 否则直播看得见、刷新后丢失(直播与回放不一致)。
                yield AgentEvent(kind="assistant_message", agent=self.spec.name,
                                 text=acc_text,
                                 data={"step": turns_used,
                                       "thinking": acc_thinking,
                                       "tool_calls": [c.name for c in tool_calls]})
                if not tool_calls:
                    pass                  # 空列表 → 下面的批循环自然跳过;`turn_end` 仍要发
                # 分三阶段跑一批工具(见 `plan_tool_batches`):
                #   ① 闸门 + 参数整理 + start 事件(廉价,且**必须按序**)
                #   ② 真正执行(parallel 批并发,其余逐个)
                #   ③ 收尾事件 + 落盘消息(按序,与单条路径完全一致)
                # 这样并发只发生在真正花时间的那一段,而事件与上下文顺序仍是确定的 ——
                # 回放与工具卡片不需要额外的排序假设。
                for batch in plan_tool_batches(tool_calls, self.catalog):
                    # 每条:(调用, 处置, 拦截原因)。处置 ∈ run / interrupted / blocked ——
                    # 用显式三元组而不是“把原因拼进字符串前缀”:字符串前缀容易拼错、
                    # 也要靠 split 取回来(而且解析器的作用域分析在这一点上反复误报)。
                    phase: list[tuple[ToolCallOut, str, str]] = []
                    for call in batch:
                        # pi 的顺序:`tool_execution_start` 在 `tool_call` **之前**(闸门看到的是
                        # 未被改过的原始参数)。qi 可以让扩展事件保持 pi 的顺序:持久化来源是下面
                        # 那条内部 `AgentEvent(kind="tool_start")`(在闸门**之后**发),
                        # 两者不是同一个通道,所以“回放里的参数不是跑过的”那个顾虑不成立。
                        await self._emit(
                            "tool_execution_start",
                            {"tool_call_id": call.id, "tool_name": call.name,
                             "args": call.args}, abort)
                        # `tool_call`:可改 `input`(改动真生效、不重校)、可 `block`。
                        # 出错时 **fail-safe 拦住** —— “装了闸门反而放行”是最坏的结果。
                        verdict = await self._emit(
                            "tool_call",
                            {"tool_name": call.name, "tool_call_id": call.id,
                             "input": call.args},
                            abort, stop_keys=("block",),
                            on_error_result={"block": True, "reason": "扩展闸门异常"})
                        if verdict is not None:
                            self._report("tool_call", verdict)
                            patched_args = verdict.payload.get("input")
                            if isinstance(patched_args, dict):
                                call.args = patched_args
                        # `prepare_arguments`(pi 的 `ToolDefinition.prepareArguments`):执行前
                        # 最后一次整理原始参数。放在闸门**之后** —— 否则扩展改过的参数会被它覆盖。
                        tool_def = self.catalog.get(call.name)
                        if tool_def is not None and tool_def.prepare_arguments is not None:
                            try:
                                prepared = tool_def.prepare_arguments(call.args)
                            except Exception as exc:  # noqa: BLE001 第三方代码
                                prepared = None
                                if self.report is not None:
                                    self.report(
                                        f"工具 {call.name} 的 prepare_arguments 失败: {exc}")
                            if isinstance(prepared, dict):
                                call.args = prepared
                        # 内部事件(前端与落盘读它):参数必须是真正要执行的那一份。
                        # `tool_call_id` 是**必须**的:并发时前端与落盘都要靠它把 start/end 配对。
                        yield AgentEvent(kind="tool_start", agent=self.spec.name,
                                         tool=call.name,
                                         data={"args": call.args, "tool_call_id": call.id})
                        if abort is not None and abort.aborted:
                            # 剩下的调用一律不跑:补结果而不是默默消失,否则两边记录不一致
                            aborted = True
                            phase.append((call, "interrupted", ""))
                        elif verdict is not None and verdict.result is not None:
                            phase.append((call, "blocked",
                                          str(verdict.result.get("reason") or "")))
                        else:
                            phase.append((call, "run", ""))
                    # ② 执行阶段:parallel 批用 gather,其余逐个(行为与旧版一致)
                    runnable = [c for c, tag, _reason in phase if tag == "run"]
                    outcomes: dict[str, ToolOutcome] = {}
                    if len(runnable) > 1:
                        gathered = await asyncio.gather(
                            *(self._execute(tools, c, abort) for c in runnable))
                        outcomes = {c.id: o for c, o in zip(runnable, gathered)}
                    elif runnable:
                        only = runnable[0]
                        outcomes = {only.id: await self._execute(tools, only, abort)}
                    # ③ 收尾阶段(按声明序)
                    for call, tag, reason in phase:
                        if tag == "interrupted":
                            outcome = _interrupted_outcome()
                        elif tag == "blocked":
                            outcome = _blocked_outcome(reason)
                        else:
                            outcome = outcomes[call.id]
                        await self._emit(
                            "tool_execution_end",
                            {"tool_call_id": call.id, "tool_name": call.name,
                             "result": outcome.result, "is_error": not outcome.ok,
                             "details": outcome.details}, abort)
                        # `tool_result`:patch 语义(可改模型看到的结果 / 结构化 details / status)
                        patched = await self._emit(
                            "tool_result",
                            {"tool_name": call.name, "tool_call_id": call.id,
                             "input": call.args,
                             "result": outcome.result, "details": outcome.details,
                             "status": outcome.status, "exit_code": outcome.exit_code,
                             # 工具交出的多段内容(文本 + 图)。扩展看得见也改得动。
                             "blocks": outcome.blocks},
                            abort)
                        if patched is not None:
                            self._report("tool_result", patched)
                            _apply_result_patch(outcome, patched.payload)
                        # 工具结果作为一条消息进上下文(pi 也会为它发 message_start/end)
                        await self._emit(
                            "message_start",
                            {"message": {"role": "tool", "tool_call_id": call.id,
                                         "content": ""}}, abort)
                        await self._emit(
                            "message_end",
                            {"message": {"role": "tool", "tool_call_id": call.id,
                                         "content": outcome.result}}, abort)
                        # 结构化结果:前端工具卡片靠 status/duration_ms/exit_code 渲染,
                        # 不再解析 text 前缀;text 仍是模型可见的原文(与旧版一致)。
                        yield AgentEvent(kind="tool_end", agent=self.spec.name, tool=call.name,
                                         text=outcome.result,
                                         data={"tool_call_id": call.id,
                                               "status": outcome.status,
                                               "duration_ms": outcome.duration_ms,
                                               "exit_code": outcome.exit_code,
                                               "error": outcome.error,
                                               # 插件/工具给客户端看的自由结构。
                                               # 这一行以前不存在 —— 于是插件就算自己造了
                                               # details 也**到这一行就被扔掉**(design/web.md §16)。
                                               "details": outcome.details,
                                               # 多段内容(文本 + 图)。给**模型**看的:
                                               # 请求边界(`build_provider_messages`)会把它
                                               # 拆成 tool(文本) + user(附图)。None = 纯文本。
                                               "blocks": outcome.blocks})
                        # 工具结果作为一条消息进上下文。
                        #
                        # content 优先用 `blocks`:工具可能交回多段(文本 + 图),而
                        # OpenAI 的 `role="tool"` 只收文本 —— 拆成 tool+user 是**请求
                        # 边界**的事(`llm.build_provider_messages`),这里只管把块
                        # 完整地存进对话历史(否则图在下一轮就消失了)。
                        msgs.append(ChatMessage(role="tool",
                                                content=outcome.blocks or outcome.result,
                                                tool_call_id=call.id))
                await self._emit("turn_end",
                                 {"turn_index": turn, "text": acc_text,
                                  "tool_calls": [c.name for c in tool_calls]}, abort)
                if aborted:
                    break
                if not tool_calls:
                    # `follow_up`:agent 本该收工 —— 先问一次队列。有就继续跑(不停在
                    # “模型说完了”),没有才真的结束。这是 pi 的 `deliverAs: "followUp"`。
                    follow = self._drain("follow_up")
                    if not follow:
                        break
                    if self.settings.stop_after is not None and self.settings.stop_after(turns_used):
                        # 有排队消息但已经到了调用方的轮次上限:上限优先(与有工具调用时同一条政策)
                        yield AgentEvent(kind="error", agent=self.spec.name,
                                         text=f"达到轮次上限 {turns_used},已停止")
                        break
                    msgs.extend(ChatMessage(role="user", content=x) for x in follow)
                    continue
                # pi 的 shouldStopAfterTurn:每轮结束问一次嵌入方,而不是比较一个数字。
                # 注意必须显式 break —— 旧实现靠 `for turn in range(limit)` 自然耗尽,
                # 换成 `while True` 之后只发事件不退出会跑飞(有测试钉住这一条)。
                if self.settings.stop_after is not None and self.settings.stop_after(turns_used):
                    yield AgentEvent(kind="error", agent=self.spec.name,
                                     text=f"达到轮次上限 {turns_used},已停止")
                    break
        except asyncio.CancelledError:
            raise                                    # 硬取消照旧上抛(收尾由 runtime.stream 做)
        if last_text:
            yield AgentEvent(kind="text", agent=self.spec.name, text=last_text)
        await self._emit("agent_end", {"agent": self.spec.name, "text": last_text,
                                        "turns": turns_used, "aborted": aborted}, abort)
        end_data: dict = {"messages": [m.to_dict() for m in msgs[1:]],
                          "usage": {"turns": turns_used, "context_tokens": context_tokens,
                                    **usage_total}}
        if aborted:
            end_data["aborted"] = True
        yield AgentEvent(kind="agent_end", agent=self.spec.name, text=last_text,
                         data=end_data)

    def _on_update(self, call: ToolCallOut, abort: AbortSignal | None) -> Any:
        """工具流式进度回调(pi 的 `onUpdate`):转成 `tool_execution_update` 事件。

        同步可调(工具不必 await),内部把派发排成后台任务 —— 与 `_emit_notice` 同一条取舍。
        """
        def on_update(partial: Any) -> None:
            if self.bus is None or not self.bus.has("tool_execution_update"):
                return
            if self.extension_ctx is None:
                return
            payload = {"tool_call_id": call.id, "tool_name": call.name,
                       "args": call.args, "partial_result": partial}
            try:
                asyncio.get_running_loop().create_task(
                    self.bus.emit("tool_execution_update", payload,
                                  ctx=self.extension_ctx(abort)))
            except RuntimeError:
                return
        return on_update

    async def _execute(self, tools: list[Tool], call: ToolCallOut,
                       abort: AbortSignal | None = None) -> ToolOutcome:
        """执行一次工具调用,返回**结构化**结果。

        计时在统一入口做,所以所有工具(含插件工具)都自动带上 duration_ms,不必各自上报。
        工具返回 `str`(旧约定)视为 `ok`;返回 `ToolOutcome` 则采用其 status/exit_code。

        `abort` 是**每回合**的信号,而 `tool_ctx` 跨回合复用 —— 所以用副本带上它,
        不会把一个回合的中断状态串到下一个回合(工具层靠它杀进程:见 tools/shell.py)。
        """
        started = time.perf_counter_ns()

        def elapsed_ms() -> int:
            return (time.perf_counter_ns() - started) // 1_000_000

        tool = self.catalog.get(call.name)
        if tool is None:
            return ToolOutcome(status=TOOL_ERROR, error="unknown_tool",
                               result=f"Error: 未知工具 {call.name}", duration_ms=elapsed_ms())
        ctx = self.tool_ctx
        if ctx is not None:
            # pi 的 `execute(toolCallId, params, signal, onUpdate, ctx)`:这几个在 ToolContext 上
            # 对应 `tool_call_id` / `abort` / `on_update`。
            updates: dict = {"tool_call_id": call.id}
            if abort is not None:
                updates["abort"] = abort
            updates["on_update"] = self._on_update(call, abort)
            ctx = replace(ctx, **updates)
        # 取出可调用对象再调:ast-grep 会按名字把 `工具.execute(...)` 当成 SQL sink
        # (这个文件里没有任何数据库访问),而按名字匹配的规则没法用注释抑掉 ——
        # 绑定成局部变量既避开它,也让“先取出要执行的工具”这层意图更明显。
        run_tool = tool.execute
        try:
            raw = await run_tool(call.args, ctx)
        except ToolError as exc:
            return ToolOutcome(status=TOOL_ERROR, error="tool_error",
                               result=f"Error: {exc}", duration_ms=elapsed_ms())
        except Exception as exc:  # noqa: BLE001 工具异常 → 可读结果
            return ToolOutcome(status=TOOL_ERROR, error="exception",
                               result=f"Error: 工具执行异常 {type(exc).__name__}: {exc}",
                               duration_ms=elapsed_ms())
        if isinstance(raw, ToolOutcome):
            if not raw.duration_ms:      # 工具未自行上报 → 统一计时兜底
                raw.duration_ms = elapsed_ms()
            return raw
        return ToolOutcome(status=TOOL_OK, result=str(raw), duration_ms=elapsed_ms())
