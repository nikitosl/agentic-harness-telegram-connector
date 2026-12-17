from agentic_harness_telegram_connector.events import (
    context_text,
    find_mockups,
    format_markdown,
    render_event,
    tool_images,
)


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
    assert render_event({**state, "value": "idle"}) is None
    error = {"kind": "ConversationErrorEvent", "source": "agent", "code": "LLMError", "detail": "boom"}
    assert render_event(error) == "❌ LLMError: boom"


def test_turn_end_pause_and_confirmation_are_announced():
    state = {"kind": "ConversationStateUpdateEvent", "key": "execution_status"}
    assert render_event({**state, "value": "finished"}) == "✅ Готово — ждёт вас"
    assert render_event({**state, "value": "paused"}) == "⏸ На паузе"
    assert render_event({**state, "value": "waiting_for_confirmation"}) == "🙋 Ждёт подтверждения"


def test_markdown_becomes_telegram_entities():
    [(text, entities)] = format_markdown("**Готово.** Запусти `pytest`\n\n```python\nprint(1)\n```")

    assert "**" not in text and "```" not in text
    assert {"type": "bold", "offset": 0, "length": 7} in entities
    assert any(e["type"] == "code" for e in entities)
    assert any(e["type"] == "pre" and e.get("language") == "python" for e in entities)


def test_links_to_local_files_stay_plain_text():
    # Telegram rejects the whole message when a link has no host ("url host is empty").
    [(text, entities)] = format_markdown(
        "См. [helper.mjs:38](/Users/me/src/helper.mjs:38) и [docs](https://example.com/docs)"
    )

    assert "helper.mjs:38" in text
    assert [e["url"] for e in entities if e["type"] == "text_link"] == ["https://example.com/docs"]


def test_web_links_without_a_host_stay_plain_text():
    [(_, entities)] = format_markdown("[a](https:///Users/me/a.py) [b](https://) [c](http://[::1)")

    assert not [e for e in entities if e["type"] == "text_link"]


def test_telegram_and_mail_links_are_kept():
    [(_, entities)] = format_markdown("[u](tg:user?id=1) [r](tg://resolve?domain=x) [m](mailto:a@b.c)")

    assert [e["url"] for e in entities if e["type"] == "text_link"] == [
        "tg:user?id=1", "tg://resolve?domain=x", "mailto:a@b.c",
    ]


def test_table_becomes_monospace_block():
    [(text, entities)] = format_markdown("| A | B |\n|---|---|\n| 1 | 2 |")

    assert "|" in text
    assert [e["type"] for e in entities] == ["pre"]


def test_long_markdown_is_split_without_breaking_code_blocks():
    code = "\n".join(f"line {n}" for n in range(900))
    chunks = format_markdown(f"Начало\n\n```\n{code}\n```")

    assert len(chunks) > 1
    for text, entities in chunks:
        assert len(text.encode("utf-16-le")) // 2 <= 4096
    # Each chunk keeps its part of the code block monospaced.
    assert all(any(e["type"] == "pre" for e in entities) for _, entities in chunks[1:])


def test_tool_images_come_from_completed_steps():
    event = {
        "kind": "ACPToolCallEvent",
        "status": "completed",
        "content": [
            {"type": "content", "content": {"type": "text", "text": "Screenshot"}},
            {"type": "content", "content": {"type": "image", "data": "aGVsbG8=", "mime_type": "image/png"}},
        ],
    }
    assert tool_images(event) == [b"hello"]
    assert tool_images({**event, "status": "pending"}) == []
    assert tool_images({"kind": "MessageEvent"}) == []


def test_mockup_paths_are_found_in_agent_text():
    text = (
        "Макет: `.agent/tasks/report/mockups/screen.html` и [второй](/work/.agent/tasks/x/mockups/b.htm).\n"
        "Не макет: .agent/tasks/x/plan.md"
    )
    assert find_mockups(text) == [".agent/tasks/report/mockups/screen.html", "/work/.agent/tasks/x/mockups/b.htm"]


NOW = 1_765_000_000_000  # epoch ms


def test_context_text_shows_model_effort_context_and_agent_limits():
    conv = {
        "current_model_id": "opus",
        "current_effort": "medium",
        "stats": {"usage_to_metrics": {"acp-managed": {
            "accumulated_cost": 33.92,
            "accumulated_token_usage": {"context_window": 1_000_000, "per_turn_token": 29_721},
        }}},
    }
    limits = {"id": "claude", "plan": "team", "error": None, "windows": [
        {"kind": "five_hour", "usedPercent": 18.4, "resetsAt": NOW + 2 * 3600_000},
        {"kind": "weekly_all_models", "usedPercent": 48, "resetsAt": NOW + 3 * 86400_000},
    ]}
    text = context_text(conv, limits, now=NOW)

    assert "opus" in text and "medium" in text
    assert "29.7k из 1M (3%)" in text
    assert "$" not in text
    assert "Лимиты Claude (Team):" in text
    assert "5 часов: 18% · сброс через 2 ч" in text
    assert "Неделя: 48% · сброс через 3 дн" in text


def test_context_text_explains_missing_limits():
    conv = {"current_model_id": None, "stats": None}

    assert "Лимиты Codex: войдите в Codex" in context_text(conv, {"id": "codex", "error": "not_signed_in"}, now=NOW)
    assert "Лимиты: агент сессии неизвестен" in context_text(conv, None, now=NOW)


def test_rate_limits_show_their_period():
    limits = {"id": "opencode", "plan": "bifrost", "error": None, "windows": [
        {"kind": "requests", "usedPercent": 0, "resetsAt": NOW + 60_000, "period": 3600},
    ]}

    assert "Запросы за 1 ч: 0% · сброс через 1 мин" in context_text({}, limits, now=NOW)


def test_progress_fits_telegram_even_with_a_huge_plan():
    from agentic_harness_telegram_connector.progress import Progress

    progress = Progress(started="2026-12-03T10:00:00")
    progress.add({"tool_call_id": "a", "title": "😀" * 70, "status": "pending"})
    plan = [{"content": "😀" * 70, "status": "pending"} for _ in range(60)]
    text, entities = progress.render(plan)

    size = len(text.encode("utf-16-le")) // 2
    assert size <= 4096
    assert all(e["offset"] + e["length"] <= size for e in entities)
    assert text.rstrip().endswith("😀")  # the current step is kept, older lines go first
