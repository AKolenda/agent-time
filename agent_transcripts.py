"""Read chat messages on the collector that owns them; no arbitrary file paths."""
import json
from contextlib import closing
import re
import sqlite3
from pathlib import Path

ID_PATTERN = re.compile(r"^[A-Za-z0-9_-]{6,128}$")
# T3 Code thread ids may also be "mcp:launch:<hash>" or URL-escaped subagent ids; they are only ever SQL parameters.
T3_ID_PATTERN = re.compile(r"^[A-Za-z0-9_.:%-]{6,256}$")
PAGE_SIZE = 100


def text_content(content):
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(str(x.get("text", "")) for x in content if isinstance(x, dict)
                         and x.get("type") in ("text", "input_text", "output_text"))
    return ""


def clean_text(text):
    text = re.sub(r"<(system-reminder|app-context|environment_context|skills_instructions|recommended_plugins|multi_agent_mode|user_instructions)>[\s\S]*?</\1>", "", text)
    return text.strip()[:20000]


def read_transcript(source, conversation_id, t3_root, claude_roots, codex_root, *, page_offset=None):
    """Read the full chat by default, or retain one page while scanning for totals and late titles."""
    if not (T3_ID_PATTERN if source == "T3 Code" else ID_PATTERN).fullmatch(conversation_id):
        raise ValueError("A valid chat id is required")
    messages = []
    total = 0
    end = page_offset + PAGE_SIZE if page_offset is not None else None
    title = ""

    def append(role, text, at):
        nonlocal total
        if role not in ("user", "assistant"):
            return
        text = clean_text(text)
        if text and not text.startswith("Base directory for this skill:"):
            if page_offset is None or page_offset <= total < end:
                messages.append({"role": role, "text": text, "at": at})
            total += 1

    if source == "T3 Code" and (t3_root / "statev2.sqlite").is_file():
        with closing(sqlite3.connect(f"file:{t3_root / 'statev2.sqlite'}?mode=ro", uri=True, timeout=5)) as conn:
            thread = conn.execute("select title from orchestration_v2_projection_threads where thread_id = ?", (conversation_id,)).fetchone()
            if not thread:
                return None
            title = thread[0] or ""
            for role, text, at in conn.execute("""select role, json_extract(payload_json, '$.text'), created_at
                    from orchestration_v2_projection_messages where thread_id = ? order by created_at, message_id""", (conversation_id,)):
                append(role, text or "", at)
    elif source == "T3 Code":
        database = t3_root / "state.sqlite"
        if not database.is_file():
            return None
        with closing(sqlite3.connect(f"file:{database}?mode=ro", uri=True)) as conn:
            thread = conn.execute("select title from projection_threads where thread_id = ?", (conversation_id,)).fetchone()
            if not thread:
                return None
            title = thread[0] or ""
            for role, text, at in conn.execute("select role, text, created_at from projection_thread_messages where thread_id = ? order by created_at, rowid", (conversation_id,)):
                append(role, text or "", at)
    else:
        if source == "Claude":
            file = next((f for root in claude_roots for f in root.glob(f"*/{conversation_id}.jsonl")), None)
        elif source in ("Codex", "ChatGPT"):
            file = next(codex_root.glob(f"**/*-{conversation_id}.jsonl"), None)
        else:
            raise ValueError("Unknown chat source")
        if not file:
            return None
        with file.open() as stream:
            for line in stream:
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(row, dict):
                    continue
                if source == "Claude":
                    if row.get("type") == "ai-title":
                        title = row.get("title") or title
                    if row.get("isSidechain") or row.get("isMeta"):
                        continue
                    message = row.get("message")
                    if isinstance(message, dict):
                        append(row.get("type"), text_content(message.get("content")), row.get("timestamp"))
                else:
                    payload = row.get("payload")
                    if row.get("type") == "response_item" and isinstance(payload, dict) and payload.get("type") == "message":
                        append(payload.get("role"), text_content(payload.get("content")), row.get("timestamp"))
    transcript = {"source": source, "conversationId": conversation_id, "title": title, "messages": messages}
    return transcript if end is None else _page(transcript, total, end)


def _page(transcript, total, end):
    return {**transcript, "totalMessages": total, "nextOffset": end if end < total else None}


def transcript_page(transcript, offset=0, limit=PAGE_SIZE):
    messages = transcript["messages"]
    end = offset + limit
    return _page({**transcript, "messages": messages[offset:end]}, len(messages), end)
