from agentic_harness_telegram_connector.events import render_diff, render_event, split_text


def message(source, text):
    return {
        "kind": "MessageEvent",
        "source": source,
        "llm_message": {"role": source, "content": [{"type": "text", "text": text}]},
    }


def test_agent_message_is_forwarded():
    assert render_event(message("agent", "Нашёл причину")) == "🤖 Нашёл причину"


def test_user_messages_and_tool_noise_are_skipped():
    assert render_event(message("user", "hi")) is None
    assert render_event({"kind": "ACPToolCallEvent", "source": "agent"}) is None
    assert render_event({"kind": "SystemPromptEvent", "source": "agent"}) is None
    assert render_event(message("agent", "   ")) is None


def test_finish_action_is_forwarded_as_done():
    event = {
        "kind": "ActionEvent",
        "source": "agent",
        "action": {"kind": "FinishAction", "message": "Готово, тесты зелёные"},
    }
    assert render_event(event) == "✅ Готово, тесты зелёные"


def test_error_and_stuck_states_are_forwarded():
    state = {"kind": "ConversationStateUpdateEvent", "key": "execution_status"}
    assert render_event({**state, "value": "error"}) == "❌ Сессия остановилась с ошибкой"
    assert render_event({**state, "value": "stuck"}) == "⚠️ Агент застрял"
    assert render_event({**state, "value": "running"}) is None
    error = {"kind": "ConversationErrorEvent", "source": "agent", "code": "LLMError", "detail": "boom"}
    assert render_event(error) == "❌ LLMError: boom"


def test_split_text_keeps_short_text_and_splits_on_lines():
    assert split_text("short", limit=10) == ["short"]
    assert split_text("aaaa\nbbbb\ncccc", limit=10) == ["aaaa\nbbbb", "cccc"]
    assert split_text("x" * 25, limit=10) == ["x" * 10, "x" * 10, "x" * 5]


def test_render_diff_is_unified_with_file_headers():
    diff = render_diff("a.txt", "one\n", "one\ntwo\n")
    assert "--- a/a.txt" in diff
    assert "+++ b/a.txt" in diff
    assert "+two" in diff
