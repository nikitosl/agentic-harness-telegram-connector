"""Messages that move a task to another agent, worded as in the Agentic Harness UI (utils/agent-transfer.ts)."""

# Keeps a long session summary from crowding out the rest of the message.
SESSION_SUMMARY_MAX_CHARS = 40_000


def handoff_request_prompt(to_agent):
    """Asks the old agent to bring its handoff up to date before it is stopped."""
    return "\n".join(
        [
            f'The user is moving this task to another agent ("{to_agent}") in a new session.',
            "Stop the current work and update the task's handoff file (`.agent/tasks/<task-slug>/handoff.md`):",
            "what was done, files changed, what was verified, the current state, and the next concrete step.",
            "Then reply with the handoff file's path and a short summary. Do not start anything else.",
        ]
    )


def _text(event):
    return "\n".join(p.get("text", "") for p in event["llm_message"]["content"] if p.get("type") == "text")


def _images(event):
    return [url for p in event["llm_message"]["content"] if p.get("type") == "image" for url in p["image_urls"]]


def transfer_message(source_title, from_agent, to_agent, handoff_reply, user_messages, session_summary):
    """The new session's first message and its images: the handoff, the old session's summary,
    and every user message of the old session verbatim with its images in order."""
    image_urls = []
    messages = []
    for index, event in enumerate(user_messages, start=1):
        images = _images(event)
        first = len(image_urls) + 1
        image_urls.extend(images)
        note = ""
        if images:
            note = f"\n\n[Attached: image {first}{f'–{len(image_urls)}' if len(images) > 1 else ''}]"
        messages.append(f"### Message {index} ({event['timestamp']})\n\n{_text(event)}{note}")

    handoff = (
        f"The previous agent updated the handoff and replied:\n\n{handoff_reply}"
        if handoff_reply
        else "The previous agent did not confirm a handoff update. Find the task's handoff under "
        "`.agent/tasks/*/handoff.md` and check it against the workspace."
    )
    summary = session_summary
    if summary and len(summary) > SESSION_SUMMARY_MAX_CHARS:
        summary = f"{summary[:SESSION_SUMMARY_MAX_CHARS]}\n\n[summary truncated]"

    parts = [
        f'Continue the task from the previous session "{source_title}" ({from_agent} → {to_agent}).',
        "The previous session has been stopped. Read the handoff, reconcile it with the workspace, "
        "and continue from the recorded next step.",
        f"## Handoff\n\n{handoff}",
    ]
    if summary:
        parts.append(f"## Previous session summary (tool activity, files, decisions)\n\n{summary}")
    parts.append(
        "## User messages from the previous session (verbatim, oldest first)\n\n" + "\n\n".join(messages)
    )
    return "\n\n".join(parts), image_urls
