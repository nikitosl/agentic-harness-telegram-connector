from agentic_harness_telegram_connector.questions import (
    answer_text,
    build_content,
    group_buttons,
    parse_groups,
    render_group,
)

CLAUDE_TWO = {
    "type": "object",
    "properties": {
        "question_0": {
            "type": "string",
            "title": "Кэш",
            "description": "Какую базу использовать для кэша?",
            "oneOf": [
                {"const": "Redis", "title": "Redis", "description": "быстрее"},
                {"const": "SQLite", "title": "SQLite"},
            ],
        },
        "question_0_custom": {"type": "string", "title": "Other"},
        "question_1": {
            "type": "array",
            "title": "Проверки",
            "description": "Что проверить?",
            "items": {"anyOf": [{"const": "Тесты", "title": "Тесты"}, {"const": "Линтер", "title": "Линтер"}]},
        },
        "question_1_custom": {"type": "string", "title": "Other"},
    },
}

CODEX = {
    "type": "object",
    "required": ["db", "name"],
    "properties": {
        "db": {
            "type": "string",
            "title": "Which database?",
            "oneOf": [{"const": "pg", "title": "Postgres"}, {"const": "None of the above", "title": "None of the above"}],
        },
        "db_note": {"type": "string", "title": "Additional answer or note"},
        "name": {"type": "string", "title": "Service name?"},
    },
}


def test_custom_text_fields_belong_to_the_question_before_them():
    groups = parse_groups(CLAUDE_TWO)

    assert [(g["kind"], g["field"], g["text_field"]) for g in groups] == [
        ("single", "question_0", "question_0_custom"),
        ("multi", "question_1", "question_1_custom"),
    ]
    assert groups[0]["options"][0] == {"value": "Redis", "label": "Redis", "description": "быстрее"}


def test_a_lone_text_field_is_its_own_question():
    groups = parse_groups(CODEX)

    assert [(g["kind"], g["field"], g["text_field"]) for g in groups] == [
        ("single", "db", "db_note"),
        ("text", None, "name"),
    ]
    assert groups[1]["title"] == "Service name?"


def test_message_text_numbers_several_questions():
    groups = parse_groups(CLAUDE_TWO)

    first = render_group("Please answer the following questions.", groups, 0)
    second = render_group("Please answer the following questions.", groups, 1)

    assert first.splitlines()[:2] == ["❓ Кэш (1/2)", "Какую базу использовать для кэша?"]
    assert "• Redis — быстрее" in first
    assert "• SQLite" in first
    assert "Свой вариант — ответьте на это сообщение текстом." in first
    assert "можно несколько" in second


def test_a_single_question_uses_the_agent_message():
    schema = {"type": "object", "properties": {"question_0": CLAUDE_TWO["properties"]["question_0"] | {"description": None}}}
    groups = parse_groups(schema)

    text = render_group("Какую базу использовать?", groups, 0)

    assert text.splitlines()[:2] == ["❓ Кэш", "Какую базу использовать?"]


def test_a_text_question_asks_for_a_reply():
    groups = parse_groups(CODEX)

    assert "✍️ Ответьте на это сообщение текстом." in render_group("m", groups, 1)


def test_buttons_pick_toggle_finish_and_skip():
    groups = parse_groups(CLAUDE_TWO)

    single = group_buttons(5, groups, 0, {}, last=False)
    multi = group_buttons(5, groups, 1, {"question_1": ["Линтер"]}, last=True)

    assert single == [[("Redis", "q:5:0:0"), ("SQLite", "q:5:0:1")]]
    assert multi == [
        [("Тесты", "q:5:1:0"), ("✓ Линтер", "q:5:1:1")],
        [("Готово", "qd:5:1")],
        [("Пропустить", "qs:5")],
    ]
    assert group_buttons(5, parse_groups(CODEX), 1, {}, last=True) == [[("Пропустить", "qs:5")]]


def test_answer_text_and_content():
    groups = parse_groups(CLAUDE_TWO)
    answers = {"question_0_custom": "Memcached", "question_1": ["Тесты", "Линтер"], "question_0": ""}

    assert answer_text(groups[0], answers) == "Memcached"
    assert answer_text(groups[1], answers) == "Тесты, Линтер"
    assert build_content(answers) == {"question_0_custom": "Memcached", "question_1": ["Тесты", "Линтер"]}


CODEX_ONE = {
    "type": "object",
    "required": ["color"],
    "properties": {
        "color": {
            "type": "string",
            "title": "Which color do you prefer?",
            "description": "Color",
            "oneOf": [{"const": "Blue", "title": "Blue"}],
            "_meta": {"codex": {"isOther": True}},
        },
        "color_note": {"type": "string", "title": "Additional answer or note", "_meta": {"codex": {"role": "user_note"}}},
    },
}


def test_a_codex_question_shows_its_question_not_the_generic_message():
    groups = parse_groups(CODEX_ONE)

    text = render_group("Codex needs your input to continue.", groups, 0)

    assert text.splitlines()[:2] == ["❓ Color", "Which color do you prefer?"]


def _with_preview(text):
    return {"_meta": {"_claude/askUserQuestionOption": {"preview": text}}}


DOD = "Поведение\n[ ] Кнопка экспорта\n    с фильтрами"
PREVIEWED = {
    "type": "object",
    "properties": {
        "question_0": {
            "type": "string",
            "title": "DoD",
            "description": "Согласовать DoD?",
            "oneOf": [
                {"const": "Согласен", "title": "Согласен", **_with_preview(DOD)},
                {"const": "Нужны правки", "title": "Нужны правки"},
            ],
        },
        "question_0_custom": {"type": "string", "title": "Other"},
    },
}


def test_option_previews_come_before_the_question_with_their_option_name():
    text = render_group("Please answer the following questions.", parse_groups(PREVIEWED), 0)

    assert text.startswith(f"«Согласен»:\n{DOD}\n\n❓ DoD\nСогласовать DoD?")
    assert "• Нужны правки" in text


def test_the_question_context_comes_first_then_previews_then_the_question():
    question = PREVIEWED["properties"]["question_0"] | {"description": "Я разобрал задачу. Бухгалтерия копирует руками. Согласовать DoD?"}
    schema = {"properties": {"question_0": question}}

    text = render_group("Please answer the following questions.", parse_groups(schema), 0)

    assert text.startswith(f"Я разобрал задачу. Бухгалтерия копирует руками.\n\n«Согласен»:\n{DOD}\n\n❓ DoD\nСогласовать DoD?\n")


def test_a_single_question_message_is_split_the_same_way():
    question = PREVIEWED["properties"]["question_0"] | {"description": None}
    schema = {"properties": {"question_0": question}}

    text = render_group("Я разобрал задачу. Согласовать DoD?", parse_groups(schema), 0)

    assert text.startswith(f"Я разобрал задачу.\n\n«Согласен»:\n{DOD}\n\n❓ DoD\nСогласовать DoD?\n")


def test_a_question_without_context_stays_whole():
    groups = parse_groups(CLAUDE_TWO)

    assert render_group("m", groups, 0).splitlines()[:2] == ["❓ Кэш (1/2)", "Какую базу использовать для кэша?"]


def test_a_preview_too_long_for_telegram_is_cut():
    long_option = {"const": "A", "title": "A", **_with_preview("x" * 5000)}
    schema = {"properties": {"q": PREVIEWED["properties"]["question_0"] | {"oneOf": [long_option]}}}

    text = render_group("m", parse_groups(schema), 0)

    assert len(text) < 4096
    assert "x…\n" in text
