# Claude to Codex Importer

Import Claude Code session transcripts from `~/.claude/projects` into Codex Desktop's
local session store under `~/.codex`.

The importer:

- copies Claude project transcripts into Codex rollout files
- converts Claude messages and tool calls into Codex-compatible events
- updates Codex JSONL indexes
- updates the Codex desktop SQLite thread store so imported sessions appear in the Threads sidebar

## Requirements

- macOS with local Claude Code history in `~/.claude`
- Codex Desktop with a local `~/.codex` directory
- Python 3.10+

No third-party Python dependencies are required.

## Usage

Import the current directory's Claude sessions:

```bash
python3 import_claude_resume_to_codex.py --project-path "$PWD"
```

Import all Claude projects:

```bash
python3 import_claude_resume_to_codex.py --all
```

Preview without writing:

```bash
python3 import_claude_resume_to_codex.py --project-path "$PWD" --dry-run
```

Rebuild existing imports:

```bash
python3 import_claude_resume_to_codex.py --project-path "$PWD" --force
```

Import only one Claude session:

```bash
python3 import_claude_resume_to_codex.py --project-path "$PWD" --session-id <claude-session-id>
```

## What Gets Written

- `~/.codex/sessions/YYYY/MM/DD/rollout-...jsonl`
- `~/.codex/session_index.jsonl`
- `~/.codex/sessions/index/by-dir/*.jsonl`
- `~/.codex/state_*.sqlite`

## Notes

- Imported threads are stored as Codex-visible OpenAI threads so they show up in the desktop app, while preserving the original provider as imported metadata.
- Claude-specific command scaffolding and task notifications are preserved today, so some imported threads may look noisier than native Codex threads.
