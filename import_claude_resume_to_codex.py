#!/usr/bin/env python3
"""Import Claude Code session transcripts into Codex session history.

The importer copies and converts Claude's project-scoped JSONL transcripts under
~/.claude/projects into Codex-compatible JSONL transcripts under ~/.codex/sessions,
then updates the Codex indexes and desktop thread store so imported threads
appear in the app and resume flows.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable


CLAUDE_HOME = Path(os.environ.get("CLAUDE_HOME", Path.home() / ".claude")).expanduser()
CODEX_HOME = Path(os.environ.get("CODEX_HOME", Path.home() / ".codex")).expanduser()
CLAUDE_PROJECTS_DIR = CLAUDE_HOME / "projects"
CODEX_SESSIONS_DIR = CODEX_HOME / "sessions"
CODEX_SESSION_INDEX = CODEX_HOME / "session_index.jsonl"
CODEX_BY_DIR_INDEX_DIR = CODEX_SESSIONS_DIR / "index" / "by-dir"
CODEX_VERSION_FILE = CODEX_HOME / "version.json"


@dataclass
class ClaudeSession:
    project_path: str
    session_id: str
    source_path: Path
    summary: str
    first_prompt: str
    created_at: datetime
    modified_at: datetime
    branch: str | None


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Copy and convert Claude Code resume files into Codex sessions."
    )
    parser.add_argument(
        "--project-path",
        default=os.getcwd(),
        help="Claude project path to import (defaults to current working directory).",
    )
    parser.add_argument(
        "--all",
        action="store_true",
        help="Import all Claude projects found under ~/.claude/projects.",
    )
    parser.add_argument(
        "--session-id",
        action="append",
        dest="session_ids",
        help="Import only the specified Claude session id(s).",
    )
    parser.add_argument(
        "--prefix",
        default="[Claude] ",
        help="Prefix added to imported Codex thread names.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Show what would be imported without writing any files.",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Rewrite existing imported Codex transcript files and refresh indexes.",
    )
    return parser.parse_args()


def parse_iso_datetime(value: str | None) -> datetime:
    if not value:
        return datetime.now(timezone.utc)
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    dt = datetime.fromisoformat(text)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def load_json(path: Path, default: Any) -> Any:
    if not path.exists():
        return default
    with path.open("r", encoding="utf-8") as handle:
        return json.load(handle)


def load_jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    items: list[dict[str, Any]] = []
    with path.open("r", encoding="utf-8") as handle:
        for line in handle:
            line = line.strip()
            if not line:
                continue
            items.append(json.loads(line))
    return items


def write_jsonl(path: Path, rows: Iterable[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    with tmp.open("w", encoding="utf-8") as handle:
        for row in rows:
            handle.write(json.dumps(row, ensure_ascii=False) + "\n")
    tmp.replace(path)


def append_or_replace_jsonl(path: Path, predicate_key: str, predicate_value: str, row: dict[str, Any]) -> None:
    existing = [item for item in load_jsonl(path) if item.get(predicate_key) != predicate_value]
    existing.append(row)
    write_jsonl(path, existing)


def detect_state_db_path() -> Path | None:
    candidates = sorted(CODEX_HOME.glob("state_*.sqlite"), key=lambda path: path.stat().st_mtime)
    return candidates[-1] if candidates else None


def detect_codex_cli_version() -> str:
    data = load_json(CODEX_VERSION_FILE, {})
    latest = data.get("latest_version")
    if isinstance(latest, str) and latest:
        return latest
    return "0.0.0"


def detect_default_thread_settings() -> dict[str, str]:
    defaults = {
        "sandbox_policy": json.dumps({"type": "danger-full-access"}),
        "approval_mode": "never",
        "memory_mode": "enabled",
        "cli_version": detect_codex_cli_version(),
    }

    state_db_path = detect_state_db_path()
    if state_db_path is None:
        return defaults

    query = """
        SELECT sandbox_policy, approval_mode, cli_version, memory_mode
        FROM threads
        WHERE source IN ('vscode', 'cli')
        ORDER BY updated_at DESC
        LIMIT 1
    """
    with sqlite3.connect(state_db_path) as connection:
        row = connection.execute(query).fetchone()

    if not row:
        return defaults

    sandbox_policy, approval_mode, cli_version, memory_mode = row
    return {
        "sandbox_policy": sandbox_policy or defaults["sandbox_policy"],
        "approval_mode": approval_mode or defaults["approval_mode"],
        "memory_mode": memory_mode or defaults["memory_mode"],
        "cli_version": cli_version or defaults["cli_version"],
    }


def to_unix_seconds(dt: datetime) -> int:
    return int(dt.timestamp())


def upsert_thread_row(
    session: ClaudeSession,
    transcript_path: Path,
    thread_name: str,
    first_user_message: str,
    model: str | None,
    settings: dict[str, str],
    list_created_at: datetime,
    list_updated_at: datetime,
) -> None:
    state_db_path = detect_state_db_path()
    if state_db_path is None:
        return

    query = """
        INSERT INTO threads (
            id,
            rollout_path,
            created_at,
            updated_at,
            source,
            model_provider,
            cwd,
            title,
            sandbox_policy,
            approval_mode,
            tokens_used,
            has_user_event,
            archived,
            archived_at,
            git_sha,
            git_branch,
            git_origin_url,
            cli_version,
            first_user_message,
            agent_nickname,
            agent_role,
            memory_mode,
            model,
            reasoning_effort
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(id) DO UPDATE SET
            rollout_path = excluded.rollout_path,
            created_at = excluded.created_at,
            updated_at = excluded.updated_at,
            source = excluded.source,
            model_provider = excluded.model_provider,
            cwd = excluded.cwd,
            title = excluded.title,
            sandbox_policy = excluded.sandbox_policy,
            approval_mode = excluded.approval_mode,
            git_branch = excluded.git_branch,
            cli_version = excluded.cli_version,
            first_user_message = excluded.first_user_message,
            memory_mode = excluded.memory_mode,
            model = excluded.model,
            reasoning_effort = excluded.reasoning_effort
    """

    values = (
        session.session_id,
        str(transcript_path),
        to_unix_seconds(list_created_at),
        to_unix_seconds(list_updated_at),
        "vscode",
        "openai",
        session.project_path,
        thread_name,
        settings["sandbox_policy"],
        settings["approval_mode"],
        0,
        0,
        0,
        None,
        None,
        session.branch,
        None,
        settings["cli_version"],
        first_user_message,
        None,
        None,
        settings["memory_mode"],
        model,
        None,
    )

    with sqlite3.connect(state_db_path) as connection:
        connection.execute(query, values)
        connection.commit()


def normalize_codex_dir_index_name(project_path: str) -> str:
    return re.sub(r"[^A-Za-z0-9_-]", "_", project_path) + ".jsonl"


def discover_claude_projects() -> list[tuple[str, Path]]:
    projects: list[tuple[str, Path]] = []
    if not CLAUDE_PROJECTS_DIR.exists():
        return projects

    for project_dir in sorted(CLAUDE_PROJECTS_DIR.iterdir()):
        if not project_dir.is_dir():
            continue
        index_path = project_dir / "sessions-index.json"
        if not index_path.exists():
            continue
        data = load_json(index_path, {})
        entries = data.get("entries", [])
        if not isinstance(entries, list) or not entries:
            continue

        project_path = entries[0].get("projectPath")
        if isinstance(project_path, str) and project_path:
            projects.append((project_path, index_path))
    return projects


def load_claude_sessions(project_path: str) -> list[ClaudeSession]:
    normalized_project_path = os.path.abspath(os.path.expanduser(project_path))
    index_path: Path | None = None

    for candidate_project_path, candidate_index_path in discover_claude_projects():
        if os.path.abspath(candidate_project_path) == normalized_project_path:
            index_path = candidate_index_path
            break

    if index_path is None:
        raise FileNotFoundError(
            f"Could not find a Claude sessions-index.json for {normalized_project_path!r} under {CLAUDE_PROJECTS_DIR}"
        )

    data = load_json(index_path, {})
    entries = data.get("entries", [])
    metadata_by_session: dict[str, dict[str, Any]] = {}
    for entry in entries:
        session_id = entry.get("sessionId")
        if isinstance(session_id, str) and session_id:
            metadata_by_session[session_id] = entry

    project_dir = index_path.parent
    sessions: list[ClaudeSession] = []

    for source_path in sorted(project_dir.glob("*.jsonl")):
        session_id = source_path.stem
        metadata = metadata_by_session.get(session_id, {})
        inferred = inspect_claude_transcript(source_path)

        sessions.append(
            ClaudeSession(
                project_path=normalized_project_path,
                session_id=session_id,
                source_path=source_path,
                summary=(metadata.get("summary") or inferred["summary"] or "").strip(),
                first_prompt=(metadata.get("firstPrompt") or inferred["first_prompt"] or "").strip(),
                created_at=parse_iso_datetime(metadata.get("created") or inferred["created"]),
                modified_at=parse_iso_datetime(metadata.get("modified") or inferred["modified"]),
                branch=(metadata.get("gitBranch") or inferred["branch"] or None),
            )
        )

    return sessions


def summarize_text(text: str, max_chars: int = 80) -> str:
    compact = " ".join(text.split())
    if len(compact) <= max_chars:
        return compact
    return compact[: max_chars - 1].rstrip() + "…"


def is_prompt_scaffolding(text: str) -> bool:
    compact = text.strip()
    if not compact:
        return True
    prefixes = (
        "<command-message>",
        "<command-name>",
        "<task-notification>",
        "<local-command-caveat>",
        "Base directory for this skill:",
    )
    return compact.startswith(prefixes)


def clean_thread_base(*candidates: str) -> str:
    for candidate in candidates:
        compact = " ".join(candidate.split())
        if not compact:
            continue
        if is_prompt_scaffolding(compact):
            continue
        return compact
    return ""


def inspect_claude_transcript(path: Path) -> dict[str, Any]:
    created: datetime | None = None
    modified: datetime | None = None
    first_prompt = ""
    fallback_prompt = ""
    branch: str | None = None

    with path.open("r", encoding="utf-8") as handle:
        for raw_line in handle:
            raw_line = raw_line.strip()
            if not raw_line:
                continue

            item = json.loads(raw_line)
            timestamp = item.get("timestamp")
            if isinstance(timestamp, str):
                dt = parse_iso_datetime(timestamp)
                created = created or dt
                modified = dt

            if not branch:
                candidate_branch = item.get("gitBranch")
                if isinstance(candidate_branch, str) and candidate_branch and candidate_branch != "HEAD":
                    branch = candidate_branch

            if first_prompt:
                continue

            if item.get("type") != "user":
                continue

            content = item.get("message", {}).get("content")
            if isinstance(content, str):
                text = content.strip()
                if text and not fallback_prompt:
                    fallback_prompt = text
                if text and not is_prompt_scaffolding(text):
                    first_prompt = text
                continue
            if isinstance(content, list):
                for block in content:
                    if not isinstance(block, dict):
                        text = str(block).strip()
                    elif block.get("type") == "text":
                        text = str(block.get("text", "")).strip()
                    else:
                        continue
                    if text:
                        if not fallback_prompt:
                            fallback_prompt = text
                        if not is_prompt_scaffolding(text):
                            first_prompt = text
                            break

    stat = path.stat()
    if created is None:
        created = datetime.fromtimestamp(stat.st_mtime, tz=timezone.utc)
    if modified is None:
        modified = datetime.fromtimestamp(stat.st_mtime, tz=timezone.utc)

    if not first_prompt:
        first_prompt = fallback_prompt

    return {
        "created": created.isoformat().replace("+00:00", "Z"),
        "modified": modified.isoformat().replace("+00:00", "Z"),
        "first_prompt": first_prompt,
        "summary": summarize_text(first_prompt) if first_prompt else path.stem,
        "branch": branch,
    }


def flatten_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        parts: list[str] = []
        for item in value:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict):
                item_type = item.get("type")
                if item_type in {"text", "input_text", "output_text"}:
                    text = item.get("text", "")
                    if text:
                        parts.append(str(text))
                elif item_type == "tool_result":
                    nested = flatten_text(item.get("content"))
                    if nested:
                        parts.append(nested)
                else:
                    parts.append(json.dumps(item, ensure_ascii=False))
            else:
                parts.append(str(item))
        return "\n\n".join(part for part in parts if part)
    if isinstance(value, dict):
        if "text" in value:
            return str(value["text"])
        return json.dumps(value, ensure_ascii=False)
    return str(value)


def message_record(timestamp: datetime, role: str, text: str) -> dict[str, Any]:
    content_type = "output_text" if role == "assistant" else "input_text"
    return {
        "timestamp": timestamp.isoformat().replace("+00:00", "Z"),
        "type": "response_item",
        "payload": {
            "type": "message",
            "role": role,
            "content": [{"type": content_type, "text": text}],
        },
    }


def user_event_record(timestamp: datetime, text: str) -> dict[str, Any]:
    return {
        "timestamp": timestamp.isoformat().replace("+00:00", "Z"),
        "type": "event_msg",
        "payload": {
            "type": "user_message",
            "message": text,
            "images": [],
            "local_images": [],
            "text_elements": [],
        },
    }


def agent_event_record(timestamp: datetime, text: str, phase: str = "commentary") -> dict[str, Any]:
    return {
        "timestamp": timestamp.isoformat().replace("+00:00", "Z"),
        "type": "event_msg",
        "payload": {
            "type": "agent_message",
            "message": text,
            "phase": phase,
            "memory_citation": None,
        },
    }


def function_call_record(timestamp: datetime, name: str, call_id: str, arguments: Any) -> dict[str, Any]:
    if isinstance(arguments, str):
        argument_text = arguments
    else:
        argument_text = json.dumps(arguments, ensure_ascii=False)

    return {
        "timestamp": timestamp.isoformat().replace("+00:00", "Z"),
        "type": "response_item",
        "payload": {
            "type": "function_call",
            "name": name,
            "arguments": argument_text,
            "call_id": call_id,
        },
    }


def function_output_record(timestamp: datetime, call_id: str, output: str) -> dict[str, Any]:
    return {
        "timestamp": timestamp.isoformat().replace("+00:00", "Z"),
        "type": "response_item",
        "payload": {
            "type": "function_call_output",
            "call_id": call_id,
            "output": output,
        },
    }


def extract_codex_records(session: ClaudeSession) -> tuple[list[dict[str, Any]], str | None, int]:
    records: list[dict[str, Any]] = []
    last_user_snippet: str | None = None
    visible_message_count = 0
    first_model: str | None = None

    meta_payload = {
        "id": session.session_id,
        "timestamp": session.created_at.isoformat().replace("+00:00", "Z"),
        "cwd": session.project_path,
        "originator": "Codex Desktop",
        "cli_version": detect_default_thread_settings()["cli_version"],
        "source": "vscode",
        # Codex desktop's default thread listing is scoped to the active
        # provider. Store imported Claude sessions as Codex/OpenAI threads so
        # they appear in the desktop Threads sidebar and can be continued.
        "model_provider": "openai",
        "imported_from": str(session.source_path),
        "imported_model_provider": "anthropic",
        "thread_name": session.summary or session.first_prompt or session.session_id,
    }
    if session.branch:
        meta_payload["branch"] = session.branch

    records.append(
        {
            "timestamp": session.created_at.isoformat().replace("+00:00", "Z"),
            "type": "session_meta",
            "payload": meta_payload,
        }
    )

    with session.source_path.open("r", encoding="utf-8") as handle:
        for raw_line in handle:
            raw_line = raw_line.strip()
            if not raw_line:
                continue

            item = json.loads(raw_line)
            item_type = item.get("type")
            if item_type not in {"assistant", "user"}:
                continue

            timestamp = parse_iso_datetime(item.get("timestamp"))
            message = item.get("message", {})
            role = message.get("role", item_type)
            content = message.get("content")

            if item_type == "assistant" and first_model is None:
                model = message.get("model")
                if isinstance(model, str) and model:
                    first_model = model

            if isinstance(content, str):
                text = content.strip()
                if text:
                    if role == "assistant":
                        records.append(agent_event_record(timestamp, text))
                    records.append(message_record(timestamp, role, text))
                    visible_message_count += 1
                    if role == "user":
                        records.append(user_event_record(timestamp, text))
                        last_user_snippet = text
                continue

            if not isinstance(content, list):
                continue

            item_records: list[dict[str, Any]] = []
            assistant_visible_parts: list[str] = []

            for block in content:
                if not isinstance(block, dict):
                    text = str(block).strip()
                    if not text:
                        continue
                    item_records.append(message_record(timestamp, role, text))
                    visible_message_count += 1
                    if role == "assistant":
                        assistant_visible_parts.append(text)
                    if role == "user":
                        item_records.append(user_event_record(timestamp, text))
                        last_user_snippet = text
                    continue

                block_type = block.get("type")
                if block_type == "text":
                    text = str(block.get("text", "")).strip()
                    if not text:
                        continue
                    item_records.append(message_record(timestamp, role, text))
                    visible_message_count += 1
                    if role == "assistant":
                        assistant_visible_parts.append(text)
                    if role == "user":
                        item_records.append(user_event_record(timestamp, text))
                        last_user_snippet = text
                elif block_type == "tool_use":
                    call_id = str(block.get("id") or "")
                    name = str(block.get("name") or "claude_tool")
                    arguments = block.get("input")
                    if call_id:
                        item_records.append(function_call_record(timestamp, name, call_id, arguments))
                elif block_type == "tool_result":
                    call_id = str(block.get("tool_use_id") or "")
                    output = flatten_text(block.get("content")).strip()
                    if call_id:
                        item_records.append(function_output_record(timestamp, call_id, output))
                else:
                    text = flatten_text(block).strip()
                    if not text:
                        continue
                    item_records.append(message_record(timestamp, role, text))
                    visible_message_count += 1
                    if role == "assistant":
                        assistant_visible_parts.append(text)
                    if role == "user":
                        item_records.append(user_event_record(timestamp, text))
                        last_user_snippet = text

            if role == "assistant" and assistant_visible_parts:
                records.append(agent_event_record(timestamp, "\n\n".join(assistant_visible_parts)))
            records.extend(item_records)

    if first_model:
        meta_payload["model"] = first_model

    return records, last_user_snippet, visible_message_count


def codex_transcript_path(session: ClaudeSession) -> Path:
    created = session.created_at.astimezone(timezone.utc)
    dirname = CODEX_SESSIONS_DIR / created.strftime("%Y") / created.strftime("%m") / created.strftime("%d")
    stamp = created.strftime("%Y-%m-%dT%H-%M-%S")
    return dirname / f"rollout-{stamp}-{session.session_id}.jsonl"


def choose_thread_name(session: ClaudeSession, prefix: str) -> str:
    base = clean_thread_base(session.summary, session.first_prompt)
    if not base:
        base = session.session_id
    return prefix + base


def import_session(
    session: ClaudeSession,
    prefix: str,
    dry_run: bool,
    force: bool,
    thread_settings: dict[str, str],
    list_created_at: datetime,
    list_updated_at: datetime,
) -> dict[str, Any]:
    transcript_path = codex_transcript_path(session)
    records, last_user_snippet, visible_message_count = extract_codex_records(session)
    thread_name = choose_thread_name(session, prefix)
    first_user_message = clean_thread_base(session.first_prompt, session.summary, last_user_snippet or "")
    if not first_user_message:
        first_user_message = thread_name

    global_index_row = {
        "id": session.session_id,
        "thread_name": thread_name,
        "updated_at": list_updated_at.isoformat().replace("+00:00", "Z"),
    }

    by_dir_row = {
        "record_type": "dir_index",
        "cwd": session.project_path,
        "session_file": str(transcript_path),
        "session_id": session.session_id,
        "created_ts": list_created_at.isoformat().replace("+00:00", "Z"),
        "modified_ts": list_updated_at.isoformat().replace("+00:00", "Z"),
        "message_count_delta": visible_message_count,
        "model": records[0]["payload"].get("model"),
        "branch": session.branch,
        "last_user_snippet": last_user_snippet,
    }

    if dry_run:
        return {
            "session_id": session.session_id,
            "thread_name": thread_name,
            "transcript_path": str(transcript_path),
            "messages": visible_message_count,
            "status": "would_import",
        }

    if transcript_path.exists() and not force:
        transcript_status = "exists"
    else:
        write_jsonl(transcript_path, records)
        transcript_status = "written"

    append_or_replace_jsonl(CODEX_SESSION_INDEX, "id", session.session_id, global_index_row)

    by_dir_index_path = CODEX_BY_DIR_INDEX_DIR / normalize_codex_dir_index_name(session.project_path)
    append_or_replace_jsonl(by_dir_index_path, "session_id", session.session_id, by_dir_row)

    upsert_thread_row(
        session=session,
        transcript_path=transcript_path,
        thread_name=thread_name,
        first_user_message=first_user_message,
        model=records[0]["payload"].get("model"),
        settings=thread_settings,
        list_created_at=list_created_at,
        list_updated_at=list_updated_at,
    )

    return {
        "session_id": session.session_id,
        "thread_name": thread_name,
        "transcript_path": str(transcript_path),
        "messages": visible_message_count,
        "status": transcript_status,
    }


def select_sessions(args: argparse.Namespace) -> list[ClaudeSession]:
    sessions: list[ClaudeSession] = []

    if args.all:
        for project_path, _index_path in discover_claude_projects():
            sessions.extend(load_claude_sessions(project_path))
    else:
        sessions = load_claude_sessions(args.project_path)

    if args.session_ids:
        allowed = set(args.session_ids)
        sessions = [session for session in sessions if session.session_id in allowed]

    sessions.sort(key=lambda item: (item.project_path, item.modified_at, item.session_id))
    return sessions


def main() -> int:
    args = parse_args()
    sessions = select_sessions(args)

    if not sessions:
        print("No Claude sessions matched the requested scope.")
        return 1

    results = []
    thread_settings = detect_default_thread_settings()
    imported_now = datetime.now(timezone.utc)
    for offset_seconds, session in enumerate(sessions):
        # Make imported threads appear as fresh Codex activity so they show up in
        # the desktop sidebar's default "Relevant" view.
        list_updated_at = imported_now + timedelta(seconds=offset_seconds)
        list_created_at = list_updated_at
        results.append(
            import_session(
                session,
                args.prefix,
                args.dry_run,
                args.force,
                thread_settings,
                list_created_at=list_created_at,
                list_updated_at=list_updated_at,
            )
        )

    print(f"Imported {len(results)} Claude session(s) into Codex." if not args.dry_run else f"Planned {len(results)} Claude session(s) for import.")
    for result in results[:50]:
        print(
            f"- {result['session_id']} | {result['status']} | {result['thread_name']} -> {result['transcript_path']}"
        )
    if len(results) > 50:
        print(f"... {len(results) - 50} more")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
