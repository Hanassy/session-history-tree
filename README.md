# Session History Tree

A table of contents for a long Claude session. The model that runs the skill reads the **whole**
session (every turn from before each context compaction, and the archived and resumed transcript
files it continues from) and builds a **topic tree** (3+ levels) over its prompts: every node carries a summary of what
is under it, every leaf lists the exchanges with their dates, and opening one shows the
**original** prompt and reply. It works in **Claude Code** and in **Claude chat**.

![The viewer: topic tree with size bars, prompt list, details with the original](docs/screenshot.png)

**[Live demo](https://Hanassy.github.io/session-history-tree/demo.html)**: a fictional session
with a compaction and a model switch.

## Why

Long sessions lose detail. When the context fills up, older turns are replaced by a summary,
and what the summary dropped is gone from the model's view. The transcript on disk still has
everything. This skill puts an index over that transcript, so you (or the model) can find what
was asked, decided and changed, and read the original rather than a summary of a summary.

## What it does

- **Topic tree, built by the model.** Three or more levels, by topic rather than by prompt order.
  An exchange that covers several topics keeps one primary leaf and can be linked to others,
  within a scope you set (`--lift`).
- **Summaries at every level.** Each node summarizes everything below it; each exchange has a
  summary of its prompt and of its reply. The originals are not copied into the state, only
  pointers to them (file, byte offset, length).
- **The whole code project, without the code.** In Claude Code it covers every conversation in the
  project's transcript folder: segments before and after context compactions, resumed and archived
  files (`.jsonl`, `.jsonl.gz`), Claude Desktop continuation files, worktrees, and model switches.
  Code blocks and tool output are not sent to the model; a leaf still opens the full original.
  `--session-only` limits it to the current conversation. Other projects stay out.
- **Incremental.** Each run adds what is new and refreshes only the summaries on the affected
  paths. The tree is rebuilt only when you ask.
- **Viewer.** One HTML file with the tree, cluster sizes as fill bars, search, date filters,
  session events (compactions, resumes, model switches) and RTL support. In Claude Code,
  `serve` opens it with a local read-only server that reads originals on demand.

## Safety: read-only, with proof

- Transcripts are only ever opened with `O_RDONLY`. Every write goes through one guard that
  refuses source folders, transcript files and anything outside the skill's own state folder.
- Every scan stores a SHA-256 of the already-read part of each transcript (transcripts are
  append-only); `verify` recomputes it and reports any changed byte.
- The local server binds to `127.0.0.1`, needs a random token, answers only known ids, and has
  no write route.

## Cost control

Reading and summarizing originals is the expensive part. Before any of it, `estimate` (a dry run
that costs nothing) shows prompts, tokens, time and, when you give prices, cost, and the run
stops in code until you approve. You can run the heavy part on a smaller model in sub-agents
(`--model haiku`, optional `--effort low`), and refine a cheap build later with a stronger model
(`review`), which re-reads originals only for suspect summaries, under a hard cap
(`--max-reread 10%` of the source bytes).

## Install

**Claude chat (claude.ai / desktop):** download `session-history-tree.skill` from
[Releases](https://github.com/Hanassy/session-history-tree/releases) (or build it with
`scripts/build-skill.sh`), then upload it in Settings → Skills.

**Claude Code, as a plugin:**
```
/plugin marketplace add Hanassy/session-history-tree
/plugin install session-history-tree@session-history-tree-tools
```
Then run `/session-history-tree:session-history-tree`.

**Claude Code, by hand:** copy `plugins/session-history-tree/skills/session-history-tree/` to
`~/.claude/skills/` (or a project's `.claude/skills/`) and run `/session-history-tree`.

Requires Python 3.8+ (standard library only). On Windows the command may be `python` rather than
`python3`.

## Use

Ask for it in words ("show me a tree of this session") or run the skill. Options you can add:

| Option | Effect |
|---|---|
| `--model haiku` / `sonnet` / `opus` | run the reading and summarizing in sub-agents on that model |
| `--effort low…max` | reasoning effort of those sub-agents |
| `--lift 0`/`1`/`2`/…/`no` | how far an exchange's other topics may be placed (0 = one leaf only) |
| `review --model opus --max-reread 10%` | a stronger model refines the tree from the summaries |
| `hook on` / `hook off` | Claude Code only, opt-in: collect new prompts and recall matching originals on every prompt |

The skill's full instructions, which the model follows, are in
[`SKILL.md`](plugins/session-history-tree/skills/session-history-tree/SKILL.md); the mechanics
are in one standard-library script, `scripts/stm.py`.

## Limitations

- Estimates are rough (±40%): token counts depend on language and on how much tool output the
  turns contain.
- In chat there are no transcript files: the skill reads the conversation through Claude's own
  conversation tool, and the viewer keeps the text (pointers work only in Claude Code).
- Claude Desktop continues a long conversation in new transcript files without a link; the skill
  joins them by their shared conversation title. A continuation without a title can be added with
  `scan --with`.
- Claude Code deletes terminal/IDE transcripts 30 days after their last use (`cleanupPeriodDays`;
  Claude Desktop conversations are kept). Parts deleted that way cannot be read back by any tool.
  Run `diagnose` to see what is still on disk, and set e.g. `"cleanupPeriodDays": 3650` in
  `~/.claude/settings.json` to keep long sessions in the future.
- The transcript format belongs to Claude Code and can change; if a scan finds fewer prompts than
  expected, please open an issue with the `scan` output.
- Recall into new prompts (`hook on`) retrieves what is *similar*, not what is *current*. In long
  projects, decisions change; the repository and your `CLAUDE.md` remain the source of truth.

## License

MIT, see [LICENSE](LICENSE).
