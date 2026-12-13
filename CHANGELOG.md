# Changelog

## 8.0.0
- A fresh session in the same project adopts the newest existing per-session tree, so large runs can
  start from a short conversation (much less overhead per sub-agent call).
- Claude Code default scope is the whole code project: every transcript in the session's project
  folder (plus worktree/`/cd` folders it continues from), one tree per project. `--session-only`
  keeps the old per-conversation scope. An older per-session state is copied in once.
- Code is not sent to the model: fenced code blocks become `[code: lang, N lines]` in `pending` and
  `reread` (`--keep-code` to disable). Opening a leaf still shows the full original.

## 7.4.0
- Same-title rule: transcripts with the same Claude Desktop conversation title in the session's
  project folder(s) are scanned as one conversation (`--no-same-title` to turn off).
- Prompts copied between continuation files (same time and text) are counted once.

## 7.3.0
- `scan --with ID|FILE`: add transcripts of the same conversation that carry no link (Claude Desktop
  continuations); remembered for later runs.
- `diagnose --find TEXT` names the transcript holding an old message; files with the same Desktop
  title are flagged. The retention note is no longer shown for Desktop conversations.

## 7.2.0
- Lineage follows the session into other project folders (worktrees, `/cd`); unrelated sessions are
  filtered out with a cheap read-only pre-check before any file is parsed.
- `diagnose` lists every folder the session is spread over.

## 7.1.0
- Scans set-aside transcript copies of the session (`.jsonl.superseded-*`, `.orphaned-*.jsonl`);
  earlier versions skipped them, so an early part of a long session could be missing from the tree.
- New read-only `diagnose` command: session files and date ranges, earlier parts no longer on disk,
  and the `cleanupPeriodDays` retention setting (Claude Code deletes transcripts after 30 days by default).

## 7.0.0
- Topic links with `--lift` scope; homeless parts.
- `review` pass with a hard `--max-reread` cap.
- Sub-agents on another model (`--model`, `--effort`).
- Cost `estimate` and approval gate; measured context; chat reading range.
- Opt-in `hook` mode (auto-collect + recall).
- Summaries at every level; pointers instead of copies; `serve`, `fetch`, `verify`.
