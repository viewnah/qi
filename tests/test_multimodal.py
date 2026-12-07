"""多模态 M1+M2:内容块契约 + 请求投影 + 工具多段结果。

每层钉一条**行为**,不钉实现细节:

1. `ChatMessage.content` 可以是块数组;`to_dict()` 保持内部形状(落盘/事件用它);
2. `build_provider_messages()` 是唯一的请求边界:图 → `image_url` data URL,
   非视觉模型 → 占位文本(**不删块**);
3. `role="tool"` 带图 → 拆成 `tool(文本)` + `user(附图)`,连续 tool 合并成一条 user;
4. `ToolOutcome.blocks` 从工具一路透传到上下文消息(否则图第二轮就没了)。

为什么钉这些:pi 的 `normalizeToolResultImages` 注释写得很直白 —— "Oversized images
make the provider reject the whole conversation, not just the offending turn"。
任何一条契约漏掉,表现都是**整段会话挂掉**,不是某一轮变难看。
"""

from __future__ import annotations

import asyncio
from dataclasses import replace

import pytest

from qi_agent.config import ModelEntry, ProviderConfig, QiConfig, resolve_model
from qi_agent.llm import (
    ChatMessage,
    build_provider_messages,
    chat_message_from_dict,
    text_of_content,
)
from qi_agent.models import TOOL_OK, ToolOutcome

PNG_B64 = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="


def _image(data: str = PNG_B64, mime: str = "image/png") -> dict:
    return {"type": "image", "data": data, "mimeType": mime}


def _text(text: str) -> dict:
    return {"type": "text", "text": text}


# ── 1. 内容块契约 ────────────────────────────────────────


def test_str_content_still_projects_as_str():
    """纯文本消息的请求形状与改动前**逐字一致**(不能给所有用户多发一次数组)。"""
    msg = ChatMessage(role="user", content="你好")
    assert build_provider_messages([msg], supports_image=True) == [
        {"role": "user", "content": "你好"}]


def test_to_dict_keeps_internal_shape():
    """`to_dict()` 是落盘/事件形状:块原样透传,不投影成 provider 形状。"""
    blocks = [_text("见下图"), _image()]
    msg = ChatMessage(role="user", content=blocks)
    d = msg.to_dict()
    assert d["content"] == blocks          # 原样,里面有 "data" 而不是 "image_url"
    assert d["content"][1]["type"] == "image"


def test_text_property_drops_images():
    """`msg.text` 只取文本:日志/摘要/搜索都该用它,别 `str(content)`。"""
    msg = ChatMessage(role="user", content=[_text("第一段"), _image(), _text("第二段")])
    assert msg.text == "第一段\n第二段"
    assert text_of_content("纯字符串") == "纯字符串"


def test_tool_calls_survive_block_content():
    """assistant 消息带 tool_calls 时,投影不能把 tool_calls 丢掉。"""
    from qi_agent.llm import ToolCallOut
    msg = ChatMessage(role="assistant", content="我要读图",
                      tool_calls=[ToolCallOut(id="c1", name="read", args={"path": "a.png"})])
    d = build_provider_messages([msg], supports_image=True)[0]
    assert d["tool_calls"][0]["id"] == "c1"
    assert d["tool_calls"][0]["function"]["name"] == "read"


# ── 2. 图像投影与能力闸门 ────────────────────────────────


def test_image_projects_to_data_url():
    out = build_provider_messages(
        [ChatMessage(role="user", content=[_text("看图"), _image()])],
        supports_image=True)[0]
    assert out["content"][0] == {"type": "text", "text": "看图"}
    assert out["content"][1] == {
        "type": "image_url",
        "image_url": {"url": f"data:image/png;base64,{PNG_B64}"}}


def test_text_only_model_gets_placeholder_not_dropped_block():
    """模型看不了图:换成**可解释的占位文本**,而不是删掉 —— 删掉会让它以为读了空文件。"""
    out = build_provider_messages(
        [ChatMessage(role="user", content=[_text("看图"), _image()])],
        supports_image=False)[0]
    assert isinstance(out["content"], list)
    assert any("accepts text only" in b.get("text", "")
               for b in out["content"] if b["type"] == "text")
    assert not any(b["type"] == "image_url" for b in out["content"])


def test_image_without_data_degrades_to_placeholder():
    """块形状不全(没有 data)：**另一种**占位文案 —— 坏数据不该被说成“模型看不了图”。"""
    broken = {"type": "image", "mimeType": "image/png"}
    out = build_provider_messages(
        [ChatMessage(role="user", content=[broken])], supports_image=True)[0]
    assert out["content"] == [{"type": "text", "text": "[image omitted: block has no data]"}]


def test_all_empty_text_blocks_collapse_to_empty_string():
    """只剩空文本就退回空串:有些 provider 不收 `content: []`。"""
    out = build_provider_messages(
        [ChatMessage(role="user", content=[_text("")])], supports_image=True)[0]
    assert out["content"] == ""


# ── 3. tool 角色带图 → 拆成 tool + user ──────────────────


def test_tool_image_splits_into_tool_then_user():
    """`role="tool"` 只收文本,图必须搬到紧随其后的 user 消息里。"""
    msgs = [
        ChatMessage(role="user", content="读一下 a.png"),
        ChatMessage(role="tool", tool_call_id="c1",
                    content=[_text("Read image file [image/png]"), _image()]),
    ]
    out = build_provider_messages(msgs, supports_image=True)

    assert [m["role"] for m in out] == ["user", "tool", "user"]
    assert out[1]["content"] == "Read image file [image/png]"
    assert out[1]["tool_call_id"] == "c1"
    # 附图那条:一句说明 + 图
    assert out[2]["content"][0]["text"].startswith("Attached image(s)")
    assert out[2]["content"][1]["type"] == "image_url"


def test_tool_without_text_gets_see_attached_image():
    """只有图没有文本时不能发空 content(有些 provider 会拒)。"""
    msgs = [ChatMessage(role="tool", tool_call_id="c1", content=[_image()])]
    out = build_provider_messages(msgs, supports_image=True)
    assert out[0] == {"role": "tool", "tool_call_id": "c1",
                      "content": "(see attached image)"}


def test_empty_tool_result_gets_no_tool_output():
    msgs = [ChatMessage(role="tool", tool_call_id="c1", content="")]
    out = build_provider_messages(msgs, supports_image=True)
    assert out[0]["content"] == "(no tool output)"


def test_consecutive_tool_images_merge_into_one_user_message():
    """一轮并发调 3 个工具各回一张图 → 一条 user 附 3 张,而不是 3 条。"""
    msgs = [
        ChatMessage(role="tool", tool_call_id="c1", content=[_image()]),
        ChatMessage(role="tool", tool_call_id="c2", content=[_image()]),
        ChatMessage(role="tool", tool_call_id="c3", content=[_text("纯文本结果")]),
    ]
    out = build_provider_messages(msgs, supports_image=True)

    assert [m["role"] for m in out] == ["tool", "tool", "tool", "user"]
    attached = out[-1]["content"]
    assert attached[0]["text"].startswith("Attached image(s)")
    assert sum(1 for b in attached if b["type"] == "image_url") == 2


def test_text_only_model_gets_no_user_attachment():
    """看不了图就不该多发一条 user —— 图整条不出现,占位文本由 tool 自己给。"""
    msgs = [ChatMessage(role="tool", tool_call_id="c1", content=[_image()])]
    out = build_provider_messages(msgs, supports_image=False)
    assert [m["role"] for m in out] == ["tool"]


def test_text_only_tool_placeholder_does_not_promise_an_image():
    """看不了图时不能说 "see attached image" —— 那条附件永远不会到达。

    模型会照着这句去找图,找不到就反复重试或声称自己看过了。说清楚是能力阙。
    """
    msgs = [ChatMessage(role="tool", tool_call_id="c1", content=[_image()])]
    out = build_provider_messages(msgs, supports_image=False)
    assert "attached" not in out[0]["content"]
    assert "accepts text only" in out[0]["content"]
    # 能看图时仍然是 pi 那句(带着附件真的存在)
    ok = build_provider_messages(msgs, supports_image=True)
    assert ok[0]["content"] == "(see attached image)"


def test_image_between_two_tool_runs_does_not_merge_across_user():
    """中间隔着一条 user 的两段 tool 结果不能被合并成同一条附图。"""
    msgs = [
        ChatMessage(role="tool", tool_call_id="c1", content=[_image()]),
        ChatMessage(role="user", content="继续"),
        ChatMessage(role="tool", tool_call_id="c2", content=[_image()]),
    ]
    out = build_provider_messages(msgs, supports_image=True)
    assert [m["role"] for m in out] == ["tool", "user", "user", "tool", "user"]


# ── 4. 序列化往返 + 能力声明 ─────────────────────────────


def test_roundtrip_keeps_image_blocks():
    """会话 JSONL 读了再写,图必须还在(原来那版 `str(content)` 会把它变成字符串)。"""
    blocks = [_text("Read image file [image/png]"), _image()]
    msg = ChatMessage(role="tool", tool_call_id="c1", content=blocks)
    restored = chat_message_from_dict(msg.to_dict())
    assert restored.content == blocks
    # 再投影一次,得到的请求形状与直接投影一致
    assert build_provider_messages([restored], supports_image=True) == \
        build_provider_messages([msg], supports_image=True)


def test_legacy_string_content_still_loads():
    """旧会话里 content 是字符串,过了反序列化不能变形。"""
    restored = chat_message_from_dict({"role": "user", "content": "老消息"})
    assert restored.content == "老消息"
    assert restored.text == "老消息"


def test_weird_content_types_do_not_crash():
    """脏数据(数字 / None / dict)不该抛 —— 一行坏数据不能毁掉整个会话。"""
    for bad in (None, 42, {"a": 1}):
        msg = chat_message_from_dict({"role": "user", "content": bad})
        assert isinstance(msg.content, str)


def _cfg(input_types: list[str]) -> QiConfig:
    return QiConfig(providers={"p": ProviderConfig(
        baseUrl="https://example.test", api="openai-completions",
        models=[ModelEntry(id="m", input=input_types)])})


def test_resolve_model_carries_input():
    resolved = resolve_model(_cfg(["text", "image"]), "p", "m")
    assert resolved.input == ["text", "image"]
    assert resolved.supports_image is True


def test_resolve_model_defaults_to_text_only():
    """没声明 `input` 就不是视觉模型:宁可不发图,也不发出去等 400。"""
    assert resolve_model(_cfg(["text"]), "p", "m").supports_image is False
    assert resolve_model(QiConfig(), "p", "m").input == ["text"]


def test_supports_image_is_case_and_space_insensitive():
    assert resolve_model(_cfg([" Text ", "IMAGE"]), "p", "m").supports_image is True


# ── 5. ToolOutcome.blocks 透传 ───────────────────────────


def test_tool_outcome_blocks_default_none():
    """不给 blocks 的工具行为完全不变。"""
    assert ToolOutcome(status=TOOL_OK, result="hi").blocks is None


def test_model_view_exposes_input():
    """扩展能 `if "image" in ctx.model.input` —— 这是它唯一的自查通道。"""
    from qi_agent.extensions import ModelView
    resolved = resolve_model(_cfg(["text", "image"]), "p", "m")
    view = ModelView.from_resolved(resolved)
    assert view.input == ["text", "image"]
    assert view.supportsImage is True


def test_model_view_defaults_to_text():
    from qi_agent.extensions import ModelView
    view = ModelView.from_resolved(resolve_model(QiConfig(), "p", "m"))
    assert view.input == ["text"]
    assert view.supportsImage is False


def test_tool_result_patch_can_set_blocks():
    """扩展可以在 `tool_result` 钩子里替工具交出多段内容。"""
    from qi_agent.runner import _apply_result_patch

    outcome = ToolOutcome(status=TOOL_OK, result="纯文本")
    _apply_result_patch(outcome, {"blocks": [_image()]})
    assert outcome.blocks == [_image()]

    # None / 空 list 表示退回纯文本
    _apply_result_patch(outcome, {"blocks": None})
    assert outcome.blocks is None


# ── 6. 预置表的视觉标注 ──────────────────────────────────


def test_preset_marks_only_verified_vision_models():
    """预置表里标了 image 的必须是**核过厂商文档**的那些。

    这条测试钉的是「口径」而不是具体名单:`presets.py` 的规矩是宁缺毋滥 ——
    多标一个 = 每次读图都 400(而且报错在 provider 侧,与"图太大"混在一起很难查),
    少标一个 = 模型少一只眼(用户可以自己改 models.json)。所以这里只校验:
    标注过的都是白的,而几个**明确是纯文本**的模型**绝不能**被标。
    """
    from qi_agent.presets import model_entry
    from qi_agent.presets import PRESETS

    def marked(provider: str, model_id: str) -> bool:
        preset = PRESETS[provider]
        model = next(m for m in preset.models if m.id == model_id)
        return "image" in model_entry(model, preset).get("input", ["text"])

    # 官方文档写明「输入模态含图片」的
    assert marked("deepseek", "deepseek-flash")
    assert marked("zai-coding", "glm-5.3-flash")
    assert marked("qwen", "qwen3.8-flash")
    assert marked("moonshot", "kimi-k3")
    assert marked("minimax", "MiniMax-M3")
    assert marked("mimo", "mimo-v2.6-pro")

    # 官方文档写明「输入模态:文本」的 —— 标了就是 bug
    assert not marked("deepseek", "deepseek-v4-pro")
    assert not marked("zai", "glm-4.7")
    assert not marked("zai", "glm-5.2")
    assert not marked("zai-coding", "glm-5.3")          # "仅支持处理文本模态信息"
    assert not marked("zai-coding", "glm-5.3-highspeed")


def test_text_only_preset_models_omit_input_key():
    """纯文本是缺省值:不写 `input` 键,免得把 models.json 撞成噪音。"""
    from qi_agent.presets import model_entry
    from qi_agent.presets import PRESETS

    preset = PRESETS["deepseek"]
    entry = model_entry(next(m for m in preset.models if m.id == "deepseek-v4-pro"), preset)
    assert "input" not in entry


def test_preset_vision_flag_reaches_resolved_model():
    """预置 → models.json → resolve_model 整条链路上,能力声明不能掉。"""
    from qi_agent.config import with_preset_providers
    from qi_agent.config import QiConfig

    raw: dict = {}
    with_preset_providers(raw)
    cfg = QiConfig.model_validate(raw)
    assert resolve_model(cfg, "deepseek", "deepseek-flash").supports_image is True
    assert resolve_model(cfg, "deepseek", "deepseek-v4-pro").supports_image is False


# ── 7. 落盘 / 上下文 / 压缩 / 导出 / 回放(M4)───────────────
#
# 这一节钉的是「图在时间轴上活多久」。M1-M3 只保证**当轮**能看图;session/compaction/
# export/tui 任一处把 list 型 content 当 `str()` 处理,图就在重开、压缩、导出、回放时
# 消失或变成一屏 base64 —— 而且不报错,只是悄悄丢了。


def _store(tmp_path):
    from qi_agent.session import SessionStore
    return SessionStore(root=tmp_path / "sessions")


def _bare_runtime(store):
    """只测纯方法(不建 LLM / 不读配置)。"""
    from qi_agent.runtime import QiRuntime
    runtime = object.__new__(QiRuntime)
    runtime.sessions = store
    return runtime


def test_persist_tool_keeps_image_blocks_verbatim(tmp_path):
    """`blocks` 原样落盘(不截断),`result` 文本仍受 8000 字符封顶。

    截断 base64 会得到一个解码不了的坏图,而报错指向 provider —— 极难查。
    """
    from qi_agent.models import AgentEvent

    store = _store(tmp_path)
    session = store.create("落图")
    long_text = "x" * 20000
    event = AgentEvent(kind="tool_end", tool="read", text=long_text,
                       data={"status": TOOL_OK, "blocks": [_image()]})
    _bare_runtime(store)._persist_tool(session, "w", event, {"args": {}})

    entry = session.visible_entries()[-1]
    assert entry["type"] == "tool"
    assert entry["blocks"] == [_image()]          # 图完整,不截断
    assert len(entry["result"]) < len(long_text)  # 文本仍封顶


def test_persist_tool_omits_blocks_for_text_only(tmp_path):
    """纯文本工具结果不写 `blocks` 键 —— 会话文件的形状不给所有旧消费者添噪音。"""
    from qi_agent.models import AgentEvent

    store = _store(tmp_path)
    session = store.create("纯文本")
    event = AgentEvent(kind="tool_end", tool="bash", text="ok",
                       data={"status": TOOL_OK})
    _bare_runtime(store)._persist_tool(session, "w", event, {"args": {}})
    assert "blocks" not in session.visible_entries()[-1]


def test_history_brings_tool_images_back_as_user_message(tmp_path):
    """带图的工具结果进跨轮上下文(否则读了一次截图下一轮就忘了)。

    形状是 `user` 而不是 `tool`:过了那一轮就没有配对的 `tool_call_id`,
    孤儿 tool 消息在部分 provider 上是硬报错。
    """
    store = _store(tmp_path)
    session = store.create("t")
    store.append(session, {"type": "message", "role": "user", "content": "看下截图"})
    store.append(session, {"type": "tool", "tool": "read", "callId": "c1",
                           "status": "ok", "result": "# a.png [image: image/png]",
                           "blocks": [_image()]})

    history = _bare_runtime(store)._history(session)
    assert history[0].content == "看下截图"
    restored = history[1]
    assert restored.role == "user"
    assert isinstance(restored.content, list)
    assert restored.content[0]["type"] == "text"
    assert "a.png" in restored.content[0]["text"]      # 来历不能丢
    assert [b for b in restored.content if b["type"] == "image"] == [_image()]


def test_history_still_skips_text_only_tool_entries(tmp_path):
    """**回归**:纯文本工具结果照旧不进上下文(既有设计,不是这次要改的)。"""
    store = _store(tmp_path)
    session = store.create("t")
    store.append(session, {"type": "message", "role": "user", "content": "跑下测试"})
    store.append(session, {"type": "tool", "tool": "bash", "status": "ok",
                           "result": "1288 passed"})
    assert [m.role for m in _bare_runtime(store)._history(session)] == ["user"]


def test_image_block_costs_4800_chars_not_base64_length():
    """压缩预算不能把 base64 长度当文本 —— 否则刚读一张图就自己触发压缩。"""
    from qi_agent.compaction import ESTIMATED_IMAGE_CHARS, content_chars, entry_tokens

    huge = [_text("看"), _image("A" * 4_000_000)]
    assert content_chars(huge) == len("看") + ESTIMATED_IMAGE_CHARS
    # token 估算同为 chars/4
    assert entry_tokens({"type": "message", "role": "user", "content": huge}) == \
        -(-content_chars(huge) // 4)


def test_content_chars_handles_str_and_odd_shapes():
    from qi_agent.compaction import content_chars

    assert content_chars("abcd") == 4
    assert content_chars(None) == 0
    assert content_chars(["ab", {"type": "text", "text": "cd"}]) == 4
    assert content_chars(12) == 2                     # 怪形状退 str(),不抛


def test_tool_entries_with_images_are_context_entries():
    """压缩的「可吞」判定要与 `_history` 一致:带图 tool 不能被当元数据吞掉。"""
    from qi_agent.compaction import is_context_entry

    assert is_context_entry({"type": "tool", "blocks": [_image()]}) is True
    assert is_context_entry({"type": "tool", "result": "ok"}) is False
    assert is_context_entry({"type": "message", "role": "user", "content": "x"}) is True


def test_serialize_conversation_marks_images(tmp_path):
    """摘要模型输入里,图摊成占位行 —— 它不需要看像素,但**必须知道那里有张图**。

    否则摘要会出现「用户给了一个空字符串」这种错得离谱的复述。
    """
    from qi_agent.compaction import serialize_conversation

    text = serialize_conversation([
        {"type": "message", "role": "user", "content": [_text("看图"), _image()]},
        {"type": "tool", "tool": "read", "result": "# a.png",
         "blocks": [dict(_image(), width=800, height=600)]},
    ])
    assert "[User]: 看图" in text
    assert "[Image: image/png]" in text
    assert "[Tool read]" in text and "[Image: image/png (800x600)]" in text
    assert "iVBORw0KGgo" not in text                # base64 绝不能进摘要输入


def test_export_html_embeds_image_as_data_uri():
    """HTML 导出把图内联成 data URI —— 单文件自包含是它的全部意义。"""
    from types import SimpleNamespace

    from qi_agent.export_html import render_session_html

    session = SimpleNamespace(title="t", id="i", created_at="d", cwd="/w", branch=lambda: [
        {"type": "message", "role": "user", "content": [_text("看"), _image()]},
        {"type": "tool", "tool": "read", "result": "# a.png", "blocks": [_image()]},
        {"type": "tool", "tool": "bash", "result": "1288 passed"},
    ])
    html = render_session_html(session)
    assert f'src="data:image/png;base64,{PNG_B64}"' in html
    assert html.count("<img") == 2
    assert "1288 passed" not in html               # 纯文本工具结果不导


def test_replay_degrades_blocks_to_placeholder():
    """TUI 回放把多段内容摊成文本:绝不能是 Python repr(那个会铺满一屏 base64)。"""
    from qi_agent.tui import _image_caption, _replay_text

    text = _replay_text([_text("看这张"), dict(_image(), width=800, height=600)])
    assert text == "看这张\n[图片 800x600 image/png]"
    assert "iVBORw0KGgo" not in text
    assert _replay_text("纯字符串") == "纯字符串"
    assert _replay_text(None) == ""
    assert _image_caption([_image(), _text("x")]) == "[图片 image/png]"
