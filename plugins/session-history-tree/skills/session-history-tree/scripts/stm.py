#!/usr/bin/env python3
"""
stm.py - Session Tree Menu.

Builds an incremental, model-curated topic tree (>= 3 levels) over the user
prompts of Claude sessions, and renders it as a self-contained HTML viewer.

READ-ONLY GUARANTEE
  * Source transcripts are opened with os.O_RDONLY only. No code path in this
    file opens a source for writing.
  * Every write goes through safe_write(), which refuses any path inside a
    source root, any source file, any *.jsonl / *.jsonl.gz file, and anything
    outside the state dir / the explicit --out path.
  * Each scan stats every source file before and after reading and aborts
    (without saving) if anything changed under it.

Stdlib only. Python 3.8+.

Subcommands
  scan          ingest new lines from Claude Code JSONL transcripts (incremental)
  ingest-json   ingest prompts from a JSON list (chat mode / any other source)
  pending       print unclassified prompts + current tree outline (for the model)
  assign        apply the model's classification / tree operations (JSON file)
  outline       print the tree as text
  render        write the HTML viewer
  reset-tree    drop the tree (keeps prompts) -> everything becomes pending
  import-html   restore state from a previously rendered viewer
  status        short summary
"""
import argparse
import datetime as _dt
import hashlib
import gzip
import json
import os
import re
import sys
import uuid as _uuid

VERSION = 1
MIN_DEPTH = 3
HERE = os.path.dirname(os.path.abspath(__file__))
TEMPLATE = os.path.join(HERE, "..", "assets", "viewer.html")

SOURCE_ROOTS = set()      # dirs that must never be written into
SOURCE_FILES = set()      # exact files that must never be written
ALLOWED_WRITE_ROOTS = set()
TRANSCRIPT_EXT = (".jsonl", ".jsonl.gz")
# Claude Code also sets earlier copies of a session's transcript aside instead of overwriting them:
#   <session>.jsonl.superseded-<timestamp>   and   <session>.orphaned-<timestamp>-<suffix>.jsonl
TRANSCRIPT_RE = re.compile(r"\.jsonl(\.gz)?$|\.jsonl\.superseded-[^/\\]+$")


# --------------------------------------------------------------------------
# paths & guards
# --------------------------------------------------------------------------
def claude_home():
    return os.path.expanduser(os.environ.get("CLAUDE_CONFIG_DIR") or "~/.claude")


def default_state_dir():
    return os.path.join(claude_home(), "session-tree")


def _real(p):
    return os.path.realpath(os.path.expanduser(p))


def _inside(path, root):
    return path == root or path.startswith(root.rstrip(os.sep) + os.sep)


def register_source(path, exact=False):
    """Protect a source. Transcript files protect their whole folder;
    exact=True protects only the file itself (e.g. a chat-mode prompts JSON)."""
    rp = _real(path)
    if exact:
        SOURCE_FILES.add(rp)
    else:
        SOURCE_ROOTS.add(os.path.dirname(rp) if os.path.isfile(rp) else rp)


def check_writable(path):
    rp = _real(path)
    if rp in SOURCE_FILES:
        raise SystemExit(f"[read-only guard] refusing to overwrite a source file: {rp}")
    for root in SOURCE_ROOTS:
        if _inside(rp, root):
            raise SystemExit(f"[read-only guard] refusing to write inside source: {rp}")
    if TRANSCRIPT_RE.search(rp):
        raise SystemExit(f"[read-only guard] refusing to write a transcript-type file: {rp}")
    if ALLOWED_WRITE_ROOTS and not any(_inside(rp, r) for r in ALLOWED_WRITE_ROOTS):
        raise SystemExit(f"[read-only guard] path outside allowed output locations: {rp}")
    return rp


def safe_write(path, text):
    rp = check_writable(path)
    os.makedirs(os.path.dirname(rp), exist_ok=True)
    tmp = rp + ".tmp-" + _uuid.uuid4().hex[:6]
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(text)
    os.replace(tmp, rp)
    return rp


def read_only_bytes(path, offset=0):
    """Read a source with O_RDONLY. .gz archives are decompressed in memory."""
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    try:
        with os.fdopen(fd, "rb", closefd=False) as f:
            if path.endswith(".gz"):
                import gzip
                return gzip.GzipFile(fileobj=f, mode="rb").read()[offset:]
            f.seek(offset)
            return f.read()
    finally:
        os.close(fd)


def iter_events(path):
    for line in read_only_bytes(path).splitlines():
        if line.strip():
            try:
                yield json.loads(line)
            except Exception:
                continue


# --------------------------------------------------------------------------
# store
# --------------------------------------------------------------------------
def new_store():
    return {
        "version": VERSION,
        "created": now_iso(),
        "updated": now_iso(),
        "cursors": {},        # file -> {offset,size,mtime_ns,ino}
        "open_prompt": {},    # sessionId -> prompt id (for attaching replies)
        "sessions": {},       # sessionId -> {title, cwd, first, last, source}
        "prompts": {},        # id -> record
        "events": [],         # compactions, resumes, model switches
        "seen": [],           # every transcript event uuid already processed
        "segment": 1,         # increments at each compaction / resume
        "last_model": "",
        "lineage": [],        # transcript files that make up this logical session
        "files": [],          # file table for pointers: ptr = [file_index, byte_offset, length]
        "integrity": {},      # file -> {len, sha256} of the already-read (append-only) prefix
        "tree": new_tree(),
        "log": [],
        "sources": [],        # protected dirs, re-registered on every command
        "source_files": [],   # protected single files
    }


def new_tree():
    return {"id": "root", "title": "root", "desc": "", "children": [], "prompts": []}


def now_iso():
    return _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def store_path(state):
    return os.path.join(state, "store.json")


def load_store(state):
    p = store_path(state)
    store = new_store()
    if os.path.exists(p):
        with open(p, "r", encoding="utf-8") as f:
            store.update(json.load(f))
    for r in store["sources"]:
        register_source(r)
    for r in store["source_files"]:
        register_source(r, exact=True)
    for f in store.get("cursors", {}):
        register_source(f)
    return store


def remember_source(store, path, exact=False):
    rp = _real(path)
    register_source(rp, exact)
    key = "source_files" if exact else "sources"
    if rp not in store[key]:
        store[key].append(rp)


def save_store(state, store, action=None, detail=None, touch=True):
    if touch or not store.get("updated"):
        store["updated"] = now_iso()
    if action:
        store["log"].append({"time": store["updated"], "action": action, "detail": detail})
        store["log"] = store["log"][-200:]
    safe_write(store_path(state), json.dumps(store, ensure_ascii=False, indent=1))


def projects_dir():
    return os.path.join(claude_home(), "projects")


def is_transcript(fn):
    return bool(TRANSCRIPT_RE.search(fn))


def transcript_kind(fn):
    if ".superseded-" in fn:
        return "superseded"
    if ".orphaned-" in fn:
        return "orphaned"
    if fn.endswith(".gz"):
        return "archive"
    return "transcript"


def session_of_file(fn):
    """session id a transcript file name belongs to (also for set-aside copies)."""
    return os.path.basename(fn).split(".jsonl")[0].split(".orphaned-")[0]


def transcripts_in(root):
    out = []
    if os.path.isdir(root):
        for dp, dns, fns in os.walk(root):
            dns[:] = [d for d in dns if d != "subagents"]
            out.extend(os.path.join(dp, fn) for fn in fns if is_transcript(fn))
    return out


def find_session_file(sid):
    """the live transcript of a session (not a set-aside copy)."""
    for f in transcripts_in(projects_dir()):
        b = os.path.basename(f)
        if b in (sid + ".jsonl", sid + ".jsonl.gz"):
            return f
    return None


def newest_jsonl(root):
    files = [f for f in transcripts_in(root) if transcript_kind(f) in ("transcript", "archive")]
    return max(files, key=lambda f: os.stat(f).st_mtime_ns) if files else None


def current_session(args):
    """(session_id, transcript_path or None, how). Default scope = this session only."""
    if getattr(args, "_cur", None):
        return args._cur
    sid = args.session or os.environ.get("CLAUDE_CODE_SESSION_ID") or os.environ.get("CLAUDE_SESSION_ID")
    how = "--session" if args.session else ("env" if sid else "")
    path = find_session_file(sid) if sid else None
    if not path and not args.session:
        path = newest_jsonl(os.path.join(projects_dir(), project_dir_for_cwd(os.getcwd())))
        how = how or "newest in this project"
        if path and not sid:
            sid = session_of_file(path)
    args._cur = (sid or "chat", path, how or "none")
    return args._cur


def setup_state(args):
    register_source(projects_dir())   # always protected
    if args.state:
        state = _real(args.state)
    elif args.all:
        state = _real(os.path.join(default_state_dir(), "all"))
    else:
        sid, path, _ = current_session(args)
        if path and not getattr(args, "session_only", False):
            state = _real(os.path.join(default_state_dir(), "project-" + os.path.basename(os.path.dirname(path))))
            # adopt an older per-session tree of any conversation in this project folder (newest first),
            # so a run from a fresh, short session continues the existing tree
            olds = [os.path.join(default_state_dir(), session_of_file(f), "store.json")
                    for f in transcripts_in(os.path.dirname(path))]
            olds = sorted((o for o in set(olds) if os.path.isfile(o)), key=os.path.getmtime, reverse=True)
            old = olds[0] if olds else ""
            if not os.path.exists(os.path.join(state, "store.json")) and old:
                ALLOWED_WRITE_ROOTS.add(state)
                with open(old, "r", encoding="utf-8") as fh:
                    data = fh.read()
                safe_write(os.path.join(state, "store.json"), data)
        else:
            state = _real(os.path.join(default_state_dir(), sid))
    if os.path.isdir(state) and any(is_transcript(f) for f in os.listdir(state)):
        raise SystemExit(f"[read-only guard] state dir contains transcripts (looks like a source): {state}")
    ALLOWED_WRITE_ROOTS.add(state)
    return state                      # created lazily by safe_write


# --------------------------------------------------------------------------
# session lineage: one logical session can span several transcript files
# (resume / continue creates a new file that points back at the old one;
#  archives may be gzipped). Only files linked to the current one are taken.
# --------------------------------------------------------------------------
def file_index(path):
    uu, parents, leafs, sids, first = set(), set(), set(), set(), ""
    for ev in iter_events(path):
        if ev.get("uuid"):
            uu.add(ev["uuid"])
        if ev.get("parentUuid"):
            parents.add(ev["parentUuid"])
        if ev.get("logicalParentUuid"):
            parents.add(ev["logicalParentUuid"])
        if ev.get("leafUuid"):
            leafs.add(ev["leafUuid"])
        if ev.get("sessionId"):
            sids.add(ev["sessionId"])
        ts = ev.get("timestamp") or ""
        if ts and (not first or ts < first):
            first = ts
    return {"uuids": uu, "refs": (parents | leafs) - uu, "sids": sids, "first": first}


def _mentions(path, tokens):
    """cheap read-only pre-filter: does the file's raw text contain any of the tokens?"""
    if not tokens:
        return False
    pat = re.compile("|".join(re.escape(t) for t in tokens).encode())
    opener = gzip.open if path.endswith(".gz") else open
    try:
        with opener(path, "rb") as fh:
            tail = b""
            while True:
                chunk = fh.read(1 << 20)
                if not chunk:
                    return False
                if pat.search(tail + chunk):
                    return True
                tail = chunk[-80:]
    except OSError:
        return False


def lineage(start, everywhere=True):
    """start file + every earlier file it continues from (transitively).
    Looks in the start file's project folder (and its sub-folders) first; with everywhere=True it
    also looks in the other project folders, because a session that changed working directory
    (worktree, /cd) keeps its earlier transcripts under a different project folder."""
    home = os.path.dirname(start)
    local = [f for f in transcripts_in(home) if f != start]
    remote = []
    if everywhere:
        pd = projects_dir()
        if os.path.isdir(pd) and os.path.realpath(home).startswith(os.path.realpath(pd)):
            remote = [f for f in transcripts_in(pd) if os.path.dirname(f) != home and f not in local]
    idx = {start: file_index(start)}
    members = {start}
    need = set(idx[start]["refs"])
    sids = set(idx[start]["sids"])
    known = set(idx[start]["uuids"])
    my_sid = session_of_file(start)

    def take(f):
        i = idx[f]
        if (i["uuids"] & need) or (i["sids"] & sids) or session_of_file(f) == my_sid:
            members.add(f)
            need.update(i["refs"])
            sids.update(i["sids"])
            known.update(i["uuids"])
            return True
        return False

    changed = True
    while changed:
        changed = False
        for f in local:
            if f in members:
                continue
            if f not in idx:
                idx[f] = file_index(f)
            changed |= take(f)
        tokens = sorted((need - known) | sids)
        for f in remote:
            if f in members:
                continue
            if f not in idx:
                if session_of_file(f) != my_sid and not _mentions(f, tokens):
                    continue           # not indexed: may be re-checked when tokens grow
                idx[f] = file_index(f)
            changed |= take(f)
    return sorted(members, key=lambda f: (idx[f]["first"], f))


# --------------------------------------------------------------------------
# Claude Code transcript parsing
# --------------------------------------------------------------------------
SYS_RE = re.compile(r"<system-reminder>.*?</system-reminder>", re.S)
CMD_NAME_RE = re.compile(r"<command-name>(.*?)</command-name>", re.S)
CMD_ARGS_RE = re.compile(r"<command-args>(.*?)</command-args>", re.S)
SKIP_PREFIXES = (
    "<local-command-stdout>", "<local-command-stderr>", "<bash-stdout>",
    "<bash-stderr>", "[Request interrupted", "Caveat: The messages below",
)
COMPACT_PREFIX = "This session is being continued from a previous conversation"


def text_of(content):
    """Return (text, has_tool_result, n_images) for a message content."""
    if isinstance(content, str):
        return content, False, 0
    parts, tool_res, imgs = [], False, 0
    for b in content or []:
        if not isinstance(b, dict):
            continue
        t = b.get("type")
        if t == "text":
            parts.append(b.get("text", ""))
        elif t == "tool_result":
            tool_res = True
        elif t == "image":
            imgs += 1
    return "\n".join(parts), tool_res, imgs


def clean_prompt(text):
    text = SYS_RE.sub("", text).strip()
    if not text:
        return None, None
    if text.startswith(SKIP_PREFIXES):
        return None, None
    m = CMD_NAME_RE.search(text)
    if m:
        a = CMD_ARGS_RE.search(text)
        cmd = m.group(1).strip()
        if cmd in ("/clear", "/compact", "/exit", "/cost", "/status", "/help"):
            return None, None
        return (cmd + " " + (a.group(1).strip() if a else "")).strip(), "command"
    return text, "prompt"


def tool_brief(b):
    inp = b.get("input") or {}
    for k in ("file_path", "path", "command", "pattern", "url", "query", "description", "prompt"):
        if isinstance(inp.get(k), str) and inp[k].strip():
            return short(inp[k], 160)
    return ""


def project_dir_for_cwd(cwd):
    return re.sub(r"[^A-Za-z0-9]", "-", cwd)


def resolve_scan_files(args, required=True):
    """(src, files) for the requested scope; ([] when no transcript and not required)."""
    if getattr(args, "source", None):
        src = _real(args.source)
        files = [src] if os.path.isfile(src) else sorted(transcripts_in(src))
    elif args.all:
        src = _real(projects_dir())
        files = sorted(transcripts_in(src))
    elif getattr(args, "current_project", False):
        src = _real(os.path.join(projects_dir(), project_dir_for_cwd(os.getcwd())))
        files = sorted(transcripts_in(src))
    else:
        sid, path, how = current_session(args)
        if not path:
            if not required:
                return None, []
            raise SystemExit(f"no transcript file found for the current session ({sid}). "
                             "In chat, use ingest-json; otherwise pass --session ID or --source.")
        src = _real(path)
        no_lin = getattr(args, "no_lineage", False)
        files = lineage(src) if not no_lin else [src]
        if not getattr(args, "session_only", False):
            # default: the whole code project = every conversation in this session's project folder,
            # plus folders the session continues from (worktrees, /cd)
            for d in sorted({os.path.dirname(f) for f in files}):
                for g in transcripts_in(d):
                    if g not in files:
                        files.append(g)
            files = sorted(files, key=lambda f: (file_index(f)["first"], f))
            args._scope = "project"
        if getattr(args, "session_only", False) and not no_lin and not getattr(args, "no_same_title", False):
            extra = same_title_files(files)
            for g in extra:
                for h in lineage(g, everywhere=False):
                    if h not in files:
                        files.append(h)
            args._same_title = [os.path.basename(g) for g in extra]
            files = sorted(files, key=lambda f: (file_index(f)["first"], f))
        files = add_with_files(args, files)
    if not os.path.exists(src):
        raise SystemExit(f"source not found: {src}")
    return src, files


def resolve_transcript_ref(ref):
    """a session id, file name or path -> transcript path under the projects folder (read-only)."""
    if os.path.isfile(ref):
        return _real(ref)
    hits = [f for f in transcripts_in(projects_dir())
            if os.path.basename(f) == ref or session_of_file(f) == ref]
    live = [f for f in hits if transcript_kind(f) in ("transcript", "archive")]
    return _real((live or hits)[0]) if hits else None


def add_with_files(args, files):
    """files the user explicitly said belong to this session (--with), remembered in the state."""
    refs = list(getattr(args, "with_", None) or [])
    try:
        refs += load_store(setup_state(args)).get("with", [])
    except Exception:
        pass
    out = list(files)
    for ref in dict.fromkeys(refs):
        f = resolve_transcript_ref(ref)
        if not f:
            raise SystemExit(f"--with: no transcript found for {ref!r}")
        for g in lineage(f, everywhere=False):
            if g not in out:
                out.append(g)
    args._with_refs = list(dict.fromkeys(refs))
    return sorted(out, key=lambda f: (file_index(f)["first"], f))


def session_title(f):
    """Claude Desktop keeps a conversation title next to the transcript (<session>/custom-title.json)."""
    tp = os.path.join(os.path.dirname(f), session_of_file(f), "custom-title.json")
    try:
        with open(tp, "r", encoding="utf-8") as fh:
            d = json.load(fh)
    except Exception:
        return ""
    if isinstance(d, str):
        return d
    if isinstance(d, dict):
        for k in ("title", "customTitle", "name"):
            if isinstance(d.get(k), str):
                return d[k]
        for v in d.values():
            if isinstance(v, str):
                return v
    return ""


def cmd_diagnose(args):
    """Read-only report: which transcript files belong to this session, what dates they cover,
    whether earlier parts are referenced but missing from disk, and the retention setting."""
    state = setup_state(args)
    sid, path, how = current_session(args)
    if not path:
        raise SystemExit(f"no transcript file found for the current session ({sid}); diagnose is for Claude Code")
    proj = os.path.dirname(path)
    members = set(resolve_scan_files(args)[1])
    folders = sorted({os.path.dirname(f) for f in members} | {proj})
    files = []
    all_uuids, refs = set(), set()
    for f in sorted({f for d in folders for f in transcripts_in(d)} | set(members)):
        i = file_index(f)
        all_uuids |= i["uuids"]
        last = ""
        for ev in iter_events(f):
            ts = ev.get("timestamp") or ""
            if ts > last:
                last = ts
        if f in members:
            refs |= i["refs"]
        row = {"file": os.path.relpath(f, projects_dir()), "kind": transcript_kind(f), "bytes": os.path.getsize(f),
               "first": i["first"], "last": last, "title": session_title(f),
               "in_this_session": f in members}
        if args.find:
            row["contains_find"] = _mentions(f, [args.find]) or _mentions(f, [json.dumps(args.find)[1:-1]])
        files.append(row)
    missing = refs - all_uuids
    retention = {}
    for label, sp in (("user", os.path.join(claude_home(), "settings.json")),
                      ("project", os.path.join(os.getcwd(), ".claude", "settings.json")),
                      ("local", os.path.join(os.getcwd(), ".claude", "settings.local.json"))):
        try:
            with open(sp, "r", encoding="utf-8") as fh:
                v = json.load(fh).get("cleanupPeriodDays")
            if v is not None:
                retention[label] = v
        except Exception:
            pass
    mine = [x for x in files if x["in_this_session"]]
    my_titles = {x["title"] for x in mine if x["title"]}
    earliest = min((x["first"] for x in mine if x["first"]), default="")
    store = load_store(state)
    tree_first = min((p["time"] for p in store["prompts"].values() if p["time"]), default="")
    verdict = []
    if missing:
        verdict.append(f"{len(missing)} earlier message(s) this session continues from are NOT on disk any more: "
                       f"possibly removed by Claude Code's retention sweep (cleanupPeriodDays, default 30 days). "
                       f"No tool can read them from this machine; a backup of ~/.claude/projects is the only source.")
    if any(x["kind"] in ("superseded", "orphaned") for x in mine):
        verdict.append("set-aside copies (superseded/orphaned) belong to this session and are now included in scans.")
    if not retention and not my_titles:        # Desktop conversations (they have a title) are kept at any age
        verdict.append("cleanupPeriodDays is not set: terminal/IDE sessions are deleted 30 days after their last use "
                       "(sessions last used in Claude Desktop are kept, Claude Code v2.1.248+). To keep long sessions, set "
                       "e.g. \"cleanupPeriodDays\": 3650 in ~/.claude/settings.json (only the user can decide this).")
    if tree_first and earliest and tree_first[:19] > earliest[:19]:
        verdict.append(f"the tree starts at {tree_first[:10]} but this session's files go back to {earliest[:10]}: "
                       f"run the skill again to ingest the earlier files.")
    n_title = sum(1 for x in mine if x["title"]) - 1
    if n_title > 0:
        verdict.append(f"this Claude Desktop conversation is continued over {n_title + 1} transcript files with the "
                       f"same title; all are scanned (turn off with --no-same-title).")
    if args.find:
        found = [x["file"] for x in files if x.get("contains_find")]
        verdict.append(f"text {args.find!r} found in: {found or 'no transcript of these folders'}"
                       + ("" if not found or all(x['in_this_session'] for x in files if x.get('contains_find'))
                          else " -> not part of the scanned session; add with scan --with <file>"))
    if len(folders) > 1:
        verdict.append(f"this session is spread over {len(folders)} project folders (working directory changed, "
                       f"e.g. worktree or /cd); all of them are now scanned.")
    print(json.dumps({"session": sid, "found_by": how, "project_folder": proj, "session_folders": folders,
                      "files_in_project": len(files), "files_of_this_session": len(mine),
                      "session_covers": {"from": earliest, "to": max((x["last"] for x in mine), default="")},
                      "tree_covers_from": tree_first, "missing_earlier_messages": len(missing),
                      "cleanupPeriodDays": retention or "not set (default 30)",
                      "verdict": verdict or ["no gap found: every file this session references is on disk"],
                      "files": files}, ensure_ascii=False, indent=1))


def cmd_scan(args):
    state = setup_state(args)
    src, files = resolve_scan_files(args)

    store = load_store(state)
    for f in files:
        remember_source(store, f)
    check_writable(store_path(state))            # state must not live in a source
    store["lineage"] = files
    if getattr(args, "_with_refs", None):
        store["with"] = args._with_refs
    added, attached = scan_files(store, files, args)
    save_store(state, store, "scan", {"files": len(files), "new_prompts": added})
    cur = getattr(args, "_cur", None)
    pend = sum(1 for p in store["prompts"].values() if not p.get("node"))
    print(json.dumps({"session": cur[0] if cur else None, "how": cur[2] if cur else "explicit",
                      "state": state, "files": files, "segments": store["segment"],
                      "events": len(store["events"]), "new_prompts": added,
                      "replies_attached": attached, "total_prompts": len(store["prompts"]),
                      "pending": pend, "added_by_same_title": getattr(args, "_same_title", []),
                      "source_files_modified": 0}, ensure_ascii=False, indent=1))


FENCE_RE = re.compile(r"^[ \t]*(```|~~~)[ \t]*([\w.+#-]*)[^\n]*\n(.*?)(?:^[ \t]*\1[ \t]*$|\Z)", re.S | re.M)


def strip_code(text):
    """model input only: fenced code blocks -> one line '[code: lang, N lines]'. Originals untouched."""
    if not text or "```" not in text and "~~~" not in text:
        return text

    def one(m):
        n = len(m.group(3).rstrip("\n").splitlines())
        return f"[code{': ' + m.group(2) if m.group(2) else ''}, {n} lines]"
    return FENCE_RE.sub(one, text)


def for_model(args, text):
    return text if getattr(args, "keep_code", False) else strip_code(text)


def tt_key(ts, text):
    return hashlib.sha1(((ts or "")[:19] + "\0" + text.strip()).encode("utf-8")).hexdigest()[:16]


def backfill_tt(store):
    """older states have no (time, text) key: rebuild it read-only from the sources by pointer."""
    tt = store.setdefault("tt", {})
    for pid, p in store["prompts"].items():
        if p.get("tt") or not p.get("ptr"):
            continue
        try:
            ev = _line_at(store, p["ptr"], p.get("uuid"))
        except Exception:
            ev = None
        if not ev:
            continue
        t, _, _ = text_of((ev.get("message") or {}).get("content"))
        t = clean_prompt(t)[0]
        if t:
            p["tt"] = tt_key(p["time"], t)
            tt.setdefault(p["tt"], pid)


def same_title_files(files):
    """transcripts in the same project folder(s) that carry the same Claude Desktop conversation title.
    Claude Desktop continues one conversation in new transcript files without a parent link; the
    title (<session>/custom-title.json) is what ties them together."""
    titles = {session_title(f).strip() for f in files} - {""}
    if not titles:
        return []
    out = []
    for d in sorted({os.path.dirname(f) for f in files}):
        for g in transcripts_in(d):
            if g not in files and session_title(g).strip() in titles:
                out.append(g)
    return out


def scan_files(store, files, args):
    """Incremental, read-only ingest of transcript files into the store. Returns (added, attached).
    Before reading on, checks that the part read last time is still byte-identical."""
    seen = set(store["seen"])
    backfill_tt(store)
    before = {f: os.stat(f) for f in files}
    added = attached = 0
    for f in files:
        h = store["integrity"].get(f)
        if h and prefix_hash(f, h["len"])["sha256"] != h["sha256"]:
            raise SystemExit(f"[integrity] already-read content of a source changed, aborting: {f}")
    for f in files:
        st = before[f]
        cur = store["cursors"].get(f)
        offset = 0
        if cur and cur.get("ino") == st.st_ino and st.st_size >= cur["size"]:
            offset = cur["offset"]
        if cur and cur["size"] == st.st_size and cur["mtime_ns"] == st.st_mtime_ns:
            continue
        if f.endswith(".gz"):
            offset = 0                                # archives: full re-read, uuid-deduped
        data = read_only_bytes(f, offset)
        cut = data.rfind(b"\n")
        chunk = data[: cut + 1] if cut >= 0 else b""
        if f.endswith(".gz"):
            chunk = data
        fi = file_idx(store, f)
        pos = 0
        while pos < len(chunk):
            nl = chunk.find(b"\n", pos)
            end = len(chunk) if nl < 0 else nl
            line, loc = chunk[pos:end], (fi, offset + pos, end - pos)
            pos = end + 1
            if not line.strip():
                continue
            try:
                ev = json.loads(line)
            except Exception:
                continue
            u = ev.get("uuid")
            if u and u in seen:                       # resumed copies / re-reads
                continue
            if u:
                seen.add(u)
            a, b = ingest_event(store, ev, f, args, loc)
            added += a
            attached += b
        store["cursors"][f] = {"offset": offset + len(chunk), "size": st.st_size,
                               "mtime_ns": st.st_mtime_ns, "ino": st.st_ino}
        store["integrity"][f] = prefix_hash(f, store["cursors"][f]["offset"])
    for f in files:   # append-only growth is fine; replacement/truncation is not
        s2, s1 = os.stat(f), before[f]
        if s2.st_ino != s1.st_ino or s2.st_size < s1.st_size:
            raise SystemExit(f"[integrity] source replaced/truncated during scan, aborting without saving: {f}")
    store["seen"] = sorted(seen)
    return added, attached


def add_event(store, kind, ts, sid, detail):
    store["events"].append({"kind": kind, "time": ts, "session": sid,
                            "segment": store["segment"], "detail": detail})


def ingest_event(store, ev, path, args, loc=None):
    t = ev.get("type")
    sid = ev.get("sessionId") or session_of_file(path)
    new_sess = sid not in store["sessions"]
    sess = store["sessions"].setdefault(sid, {"title": "", "cwd": "", "first": "", "last": "",
                                              "source": path})
    if new_sess and len(store["sessions"]) > 1 and t in ("user", "assistant"):
        store["segment"] += 1
        add_event(store, "resume", ev.get("timestamp", ""), sid,
                  f"continued in a new transcript ({os.path.basename(path)})")
    ts = ev.get("timestamp") or ""
    if ts:
        sess["first"] = min(sess["first"] or ts, ts)
        sess["last"] = max(sess["last"] or ts, ts)
    if ev.get("cwd"):
        sess["cwd"] = ev["cwd"]
    if t == "summary" and ev.get("summary"):
        sess["title"] = sess["title"] or ev["summary"]
        return 0, 0
    if t in ("custom-title", "ai-title") and (ev.get("title") or ev.get("customTitle")):
        sess["title"] = ev.get("customTitle") or ev.get("title")
        return 0, 0
    if t == "system" and ev.get("subtype") == "compact_boundary":
        store["segment"] += 1
        add_event(store, "compaction", ts, sid, (ev.get("compactMetadata") or {}).get("trigger", "") or "context compacted")
        return 0, 0
    if ev.get("isSidechain") and not args.include_subagents:
        return 0, 0
    msg = ev.get("message") or {}

    if t == "user" and msg.get("role") == "user":
        text, tool_res, imgs = text_of(msg.get("content"))
        if ev.get("isCompactSummary") or text.lstrip().startswith(COMPACT_PREFIX):
            last = store["events"][-1] if store["events"] else None
            if not (last and last["kind"] == "compaction" and last["detail"] in ("", "manual", "auto", "context compacted")):
                store["segment"] += 1
                add_event(store, "compaction", ts, sid, "")
            store["events"][-1]["detail"] = short(text.strip(), 300)   # preview; original via ptr
            store["events"][-1]["ptr"] = list(loc) if loc else None
            return 0, 0
        if ev.get("isMeta"):
            return 0, 0
        if tool_res and not text.strip():
            return 0, 0
        text, kind = clean_prompt(text)
        if not text:
            return 0, 0
        pid = ev.get("uuid") or hashlib.sha1((sid + ts + text).encode()).hexdigest()[:16]
        if pid in store["prompts"]:
            store["open_prompt"][sid] = pid
            return 0, 0
        tk = tt_key(ts, text)
        if tk in store.setdefault("tt", {}):          # same prompt copied into a continuation file
            store["open_prompt"].pop(sid, None)
            return 0, 0
        store["tt"][tk] = pid
        store["prompts"][pid] = {
            "tt": tk, "id": pid, "uuid": ev.get("uuid", ""), "session": sid, "time": ts, "kind": kind,
            "text": text if args.store_text else "",            # default: not re-stored
            "ptr": list(loc) if loc else None, "bytes": len(text.encode("utf-8")),
            "images": imgs, "n": len(store["prompts"]) + 1, "segment": store["segment"],
            "cwd": ev.get("cwd", ""), "branch": ev.get("gitBranch", ""),
            "cc_version": ev.get("version", ""), "source": "claude-code",
            "file": os.path.basename(path), "digest": {},
            "reply": {"model": "", "tools": {}, "steps": [], "text": "", "turns": 0, "bytes": 0,
                      "rng": [], "tokens_in": 0, "tokens_out": 0, "end": ""},
            "node": None,
        }
        store["open_prompt"][sid] = pid
        return 1, 0

    if t == "assistant":
        pid = store["open_prompt"].get(sid)
        if not pid or pid not in store["prompts"]:
            return 0, 0
        r = store["prompts"][pid]["reply"]
        model = msg.get("model") or ""
        if model and model != "<synthetic>":
            if store["last_model"] and model != store["last_model"]:
                add_event(store, "model-switch", ts, sid, f"{store['last_model']} → {model}")
                store["prompts"][pid]["model_switch"] = f"{store['last_model']} → {model}"
            store["last_model"] = model
            r["model"] = model
        r["turns"] += 1
        r["end"] = ts or r["end"]
        if loc:                                   # byte range(s) of this reply in the source
            fi, off, ln = loc
            rng = r.setdefault("rng", [])
            if rng and rng[-1][0] == fi and off >= rng[-1][1]:
                rng[-1][2] = off + ln
            else:
                rng.append([fi, off, off + ln])
        u = msg.get("usage") or {}
        r["tokens_in"] += int(u.get("input_tokens") or 0) + int(u.get("cache_read_input_tokens") or 0)
        r["tokens_out"] += int(u.get("output_tokens") or 0)
        for b in msg.get("content") or []:
            if not isinstance(b, dict):
                continue
            if b.get("type") == "tool_use":
                nm = b.get("name", "?")
                r["tools"][nm] = r["tools"].get(nm, 0) + 1
                if len(r["steps"]) < 300:
                    r["steps"].append({"tool": nm, "arg": tool_brief(b), "time": ts})
            elif b.get("type") == "text" and b.get("text", "").strip():
                r["bytes"] = r.get("bytes", 0) + len(b["text"].encode("utf-8"))
                if not args.store_text:
                    continue
                if not args.reply_chars or len(r["text"]) < args.reply_chars:
                    r["text"] = (r["text"] + "\n\n" + b["text"]).strip()
                    if args.reply_chars:
                        r["text"] = r["text"][: args.reply_chars]
        return 0, 1
    return 0, 0


# --------------------------------------------------------------------------
# pointers -> originals (read-only), integrity proof
# --------------------------------------------------------------------------
def file_idx(store, f):
    files = store.setdefault("files", [])
    if f not in files:
        files.append(f)
    return files.index(f)


def read_range(path, off, length):
    """O_RDONLY read of [off, off+length). gz: decompressed stream offsets."""
    if path.endswith(".gz"):
        return read_only_bytes(path)[off: off + length]
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    try:
        os.lseek(fd, off, os.SEEK_SET)
        out = b""
        while len(out) < length:
            b = os.read(fd, length - len(out))
            if not b:
                break
            out += b
        return out
    finally:
        os.close(fd)


def prefix_hash(path, length):
    """sha256 of the first `length` bytes (whole file for .gz archives), read-only."""
    h = hashlib.sha256()
    if path.endswith(".gz"):
        fd = os.open(path, os.O_RDONLY)
        try:
            while True:
                b = os.read(fd, 1 << 20)
                if not b:
                    break
                h.update(b)
        finally:
            os.close(fd)
        return {"len": length, "sha256": h.hexdigest(), "whole_file": True}
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    try:
        left = length
        while left > 0:
            b = os.read(fd, min(left, 1 << 20))
            if not b:
                break
            h.update(b)
            left -= len(b)
    finally:
        os.close(fd)
    return {"len": length, "sha256": h.hexdigest()}


def _line_at(store, ptr, want_uuid=None):
    fi, off, ln = ptr
    f = store["files"][fi]
    raw = read_range(f, off, ln)
    try:
        ev = json.loads(raw)
    except Exception:
        ev = None
    if want_uuid and (not ev or ev.get("uuid") != want_uuid):     # fallback: locate by uuid
        ev = next((e for e in iter_events(f) if e.get("uuid") == want_uuid), None)
    return ev


def fetch_prompt(store, pid, include_subagents=False):
    """Original prompt + full reply for one prompt id, read from the source by pointer."""
    p = store["prompts"][pid]
    if not p.get("ptr"):                       # chat-mode prompts keep their own text
        r = p.get("reply") or {}
        return {"id": pid, "time": p["time"], "prompt": p.get("text", ""), "reply": r.get("text", ""),
                "steps": r.get("steps", []), "source": "stored"}
    ev = _line_at(store, p["ptr"], p.get("uuid"))
    text = ""
    if ev:
        t, _, _ = text_of((ev.get("message") or {}).get("content"))
        text = clean_prompt(t)[0] or t
    parts = []
    for fi, a, b in (p.get("reply") or {}).get("rng", []):
        chunk = read_range(store["files"][fi], a, b - a)
        for line in chunk.splitlines():
            try:
                e = json.loads(line)
            except Exception:
                continue
            if e.get("type") != "assistant" or e.get("sessionId") != p["session"]:
                continue
            if e.get("isSidechain") and not include_subagents:
                continue
            for blk in (e.get("message") or {}).get("content") or []:
                if isinstance(blk, dict) and blk.get("type") == "text" and blk.get("text", "").strip():
                    parts.append(blk["text"])
    return {"id": pid, "time": p["time"], "prompt": text, "reply": "\n\n".join(parts),
            "steps": (p.get("reply") or {}).get("steps", []), "source": store["files"][p["ptr"][0]]}


def fetch_event(store, i):
    e = store["events"][i]
    if not e.get("ptr"):
        return e.get("detail", "")
    ev = _line_at(store, e["ptr"])
    return text_of(((ev or {}).get("message") or {}).get("content"))[0] if ev else e.get("detail", "")


def cmd_fetch(args):
    state = setup_state(args)
    store = load_store(state)
    ids = list(args.ids)
    if args.path:
        node = get_path(store["tree"], [x for x in args.path.split("/") if x])
        if not node:
            raise SystemExit(f"path not found: {args.path}")
        ids += subtree_ids(node)
    ids = [i for i in ids if i in store["prompts"]]
    if (store.get("review") or {}).get("active"):
        ids = charge_reread(store, ids)
        save_store(state, store, "reread", {"ids": ids}, touch=False)
    out = [fetch_prompt(store, i) for i in ids]
    print(json.dumps(out, ensure_ascii=False, indent=1))


def cmd_verify(args):
    state = setup_state(args)
    store = load_store(state)
    res, ok = [], True
    for f, h in store.get("integrity", {}).items():
        if not os.path.exists(f):
            res.append({"file": f, "status": "missing"}); ok = False; continue
        now = prefix_hash(f, h["len"])
        same = now["sha256"] == h["sha256"]
        ok &= same
        res.append({"file": f, "checked_bytes": h["len"], "status": "identical" if same else "CHANGED"})
    print(json.dumps({"all_identical": ok, "files": res}, ensure_ascii=False, indent=1))
    if not ok:
        sys.exit(2)


def cmd_serve(args):
    """Local, read-only viewer server: the page asks for originals by id; nothing can be written."""
    import http.server
    import secrets
    import urllib.parse
    state = setup_state(args)
    store = load_store(state)
    token = secrets.token_urlsafe(16)
    html = build_html(store, args.title).replace(
        "/*__STM_API__*/null", json.dumps({"token": token}))

    class H(http.server.BaseHTTPRequestHandler):
        def _send(self, code, body, ctype="application/json; charset=utf-8"):
            b = body.encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(b)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(b)

        def do_GET(self):
            u = urllib.parse.urlparse(self.path)
            q = urllib.parse.parse_qs(u.query)
            if u.path == "/":
                if q.get("t", [""])[0] != token:
                    return self._send(403, "forbidden", "text/plain")
                return self._send(200, html, "text/html; charset=utf-8")
            if q.get("t", [""])[0] != token:
                return self._send(403, '{"error":"forbidden"}')
            if u.path == "/api/orig":
                pid = q.get("id", [""])[0]
                if pid not in store["prompts"]:          # only ids known to the state
                    return self._send(404, '{"error":"unknown id"}')
                return self._send(200, json.dumps(fetch_prompt(store, pid), ensure_ascii=False))
            if u.path == "/api/event":
                try:
                    i = int(q.get("i", ["-1"])[0]); assert 0 <= i < len(store["events"])
                except Exception:
                    return self._send(404, '{"error":"unknown event"}')
                return self._send(200, json.dumps({"text": fetch_event(store, i)}, ensure_ascii=False))
            if u.path == "/api/search":
                needle = q.get("q", [""])[0].casefold()
                hits = []
                if needle:
                    for pid in store["prompts"]:
                        o = fetch_prompt(store, pid)
                        if needle in o["prompt"].casefold() or needle in o["reply"].casefold():
                            hits.append(pid)
                return self._send(200, json.dumps({"ids": hits}))
            return self._send(404, '{"error":"not found"}')

        def do_POST(self):   # no write paths exist
            self._send(405, '{"error":"read-only"}')
        do_PUT = do_DELETE = do_PATCH = do_POST

        def log_message(self, *a):
            pass

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", args.port), H)
    url = f"http://127.0.0.1:{srv.server_address[1]}/?t={token}"
    print(json.dumps({"url": url, "note": "read-only; Ctrl-C to stop"}), flush=True)
    if not args.no_open:
        import webbrowser
        webbrowser.open(url)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


# --------------------------------------------------------------------------
# hook mode (explicit opt-in): auto-collect + auto-recall on every prompt
# --------------------------------------------------------------------------
HOOK_MARK = "hook-run"


def settings_path(scope):
    if scope == "user":
        return os.path.join(claude_home(), "settings.json")
    name = "settings.local.json" if scope == "local" else "settings.json"
    return os.path.join(os.getcwd(), ".claude", name)


def _is_ours(h):
    c = (h or {}).get("command", "")
    return "stm.py" in c and HOOK_MARK in c


def cmd_hook(args):
    path = _real(settings_path(args.scope))
    register_source(projects_dir())
    ALLOWED_WRITE_ROOTS.add(os.path.dirname(path))
    cfg = {}
    if os.path.exists(path):
        with open(path, "r", encoding="utf-8") as f:
            raw = f.read()
        try:
            cfg = json.loads(raw) if raw.strip() else {}
        except Exception:
            raise SystemExit(f"{path} is not valid JSON; not touching it")
    groups = cfg.get("hooks", {}).get("UserPromptSubmit", [])
    ours = [g for g in groups if any(_is_ours(h) for h in g.get("hooks", []))]
    if args.action == "status":
        print(json.dumps({"settings": path, "installed": bool(ours),
                          "command": ours[0]["hooks"][0]["command"] if ours else None}, ensure_ascii=False))
        return
    if os.path.exists(path):                       # one-time backup of the user's file
        bak = path + ".stm-backup"
        if not os.path.exists(bak):
            safe_write(bak, raw)
    keep = [g for g in groups if g not in ours]
    if args.action == "on":
        script = os.path.abspath(__file__).replace("\\", "/")
        py = (sys.executable or "python3").replace("\\", "/")
        cmd = (f'"{py}" "{script}" {HOOK_MARK} --k {args.k} --budget {args.budget} '
               f'--pending-note {args.pending_note}' + ("" if args.recall else " --no-recall"))
        keep.append({"hooks": [{"type": "command", "command": cmd, "timeout": 20}]})
    hooks = cfg.setdefault("hooks", {})
    if keep:
        hooks["UserPromptSubmit"] = keep
    else:
        hooks.pop("UserPromptSubmit", None)
        if not hooks:
            cfg.pop("hooks")
    safe_write(path, json.dumps(cfg, ensure_ascii=False, indent=2) + "\n")
    print(json.dumps({"settings": path, "installed": args.action == "on",
                      "backup": path + ".stm-backup" if os.path.exists(path + ".stm-backup") else None},
                     ensure_ascii=False))


_HE_PREFIX = "הובלמשכ"
_STOP = set("""the a an and or of to in on for with about what did do does we you i it is are was were
this that these those how why when where which can could should would be been from at by as
של את על מה זה זו לא כן גם איך אם עם הוא היא אני אתה את אנחנו יש אין רק כל עוד או כי אז
""".split())


def _tokens(text):
    out = []
    for t in re.findall(r"\w+", (text or "").casefold()):
        if len(t) < 2:
            continue
        out.append(t)
        if len(t) > 3 and t[0] in _HE_PREFIX:      # Hebrew one-letter prefixes (ה, ו, ב, ל, מ, ש, כ)
            out.append(t[1:])
    return out


def recall(store, query, k=3, budget=8000, skip_recent=3):
    """Rank digested prompts against the query (BM25-lite over digests + tree path) and
    return a context block with their originals, read-only by pointer."""
    import math
    q = {t for t in _tokens(query) if t not in _STOP}
    if not q:
        return ""
    idx = index_nodes(store["tree"])
    P = store["prompts"]
    ordered = sorted(P.values(), key=lambda p: (p["time"], p["n"]))
    recent = {p["id"] for p in ordered[len(ordered) - skip_recent:]} if skip_recent > 0 else set()
    docs = {}
    for p in P.values():
        if p["id"] in recent or not p.get("digest") or p.get("node") not in idx:
            continue
        node, path = idx[p["node"]]
        d = p["digest"]
        docs[p["id"]] = (_tokens(" ".join([d.get("prompt", ""), d.get("reply", ""), " ".join(path),
                                            node.get("digest", "")])), path)
    if not docs:
        return ""
    df = {}
    for toks, _ in docs.values():
        for t in set(toks):
            df[t] = df.get(t, 0) + 1
    n = len(docs)
    scored = []
    for pid_, (toks, path) in docs.items():
        tf = {}
        for t in toks:
            tf[t] = tf.get(t, 0) + 1
        hit = [t for t in q if t in tf]
        # relevance gate: at least 2 matched content words (1 if the query has only 1-2),
        # covering at least a third of the query's content words
        if len(hit) < min(2, len(q)) or len(hit) / len(q) < 0.34:
            continue
        sc = sum(math.log(1 + (n - df[t] + 0.5) / (df[t] + 0.5)) * tf[t] / (tf[t] + 1.2) for t in hit)
        scored.append((sc, pid_, path))
    scored.sort(reverse=True)
    picked = [x for x in scored if x[0] >= 0.4 * scored[0][0]][:k] if scored else []
    if not picked:
        return ""
    parts = ["Earlier parts of this session that match the new prompt (originals, read from the "
             "transcript by session-history-tree):"]
    per = max(800, (budget - 300) // len(picked))
    for sc, pid_, path in picked:
        o = fetch_prompt(store, pid_)
        body = f"\n## {' › '.join(path)} ({o['time'][:16].replace('T', ' ')})\nPrompt: {o['prompt']}\nReply: {o['reply']}"
        parts.append(body[:per] + ("…" if len(body) > per else ""))
    return "\n".join(parts)[:budget]


def cmd_hook_run(args):
    """Called by Claude Code on every prompt. Never blocks the prompt: always exit 0."""
    out = []
    try:
        data = json.loads(sys.stdin.read() or "{}")
        sid, tp, prompt = data.get("session_id"), data.get("transcript_path"), data.get("prompt", "")
        if not sid or not tp or not os.path.exists(tp):
            return
        args.session, args.state, args.all = sid, None, False
        args.include_subagents, args.store_text, args.reply_chars = False, False, 0
        state = setup_state(args)
        store = load_store(state)
        src = _real(tp)
        files = store["lineage"] if src in store.get("lineage", []) else lineage(src)
        for f in files:
            remember_source(store, f)
        store["lineage"] = files
        added, _ = scan_files(store, files, args)                  # auto-collect (read-only)
        save_store(state, store, "hook", {"new_prompts": added}) if added else None
        if args.recall and not prompt.lstrip().startswith("/"):    # auto-recall
            ctx = recall(store, prompt, k=args.k, budget=args.budget, skip_recent=args.skip_recent)
            if ctx:
                out.append(ctx)
        pend = sum(1 for p in store["prompts"].values() if not p.get("node") or not p.get("digest"))
        if args.pending_note and pend >= args.pending_note:
            out.append(f"session-history-tree: {pend} prompts of this session are collected but not yet "
                       f"classified or summarized in the tree; the session-history-tree skill's pending/assign "
                       f"steps place them.")
    except BaseException as e:                     # never break the user's prompt
        try:
            sys.stderr.write(f"session-history-tree hook: {e}\n")
        except Exception:
            pass
    finally:
        if out:
            print(json.dumps({"hookSpecificOutput": {"hookEventName": "UserPromptSubmit",
                                                     "additionalContext": "\n\n".join(out)[:9500]}},
                             ensure_ascii=False))
        sys.exit(0)


# --------------------------------------------------------------------------
# cost estimate + approval gate (nothing goes to the model before the user approves)
# --------------------------------------------------------------------------
BYTES_PER_TOKEN = 3.2      # rough mix: ~4 for English text, ~2.5 for Hebrew (2 bytes/char)
FREE_ITEMS = 5             # backlogs up to this size need no approval


def _backlog(store):
    return sorted((p for p in store["prompts"].values() if not p.get("node") or not p.get("digest")),
                  key=lambda p: (p["time"], p["n"]))


def _plan_id(items):
    return hashlib.sha1("|".join(p["id"] for p in items).encode()).hexdigest()[:8]


def _item_bytes(p, chars, reply_chars):
    r = p.get("reply") or {}
    pb = p.get("bytes") or len(p.get("text", "").encode("utf-8"))
    rb = r.get("bytes") or len(r.get("text", "").encode("utf-8"))
    return min(pb, int(chars * 1.6)) + min(rb, int(reply_chars * 1.6))   # pending caps by chars


def context_from_transcript(path, window=200000):
    """Tokens currently in context, approximated from the live transcript: bytes after the last
    compaction (compact_boundary / compact summary) of the current file. Read-only."""
    data = read_only_bytes(path)
    cut = 0
    for marker in (b'"compact_boundary"', b'"isCompactSummary":true', b'"isCompactSummary": true'):
        i = data.rfind(marker)
        if i > cut:
            cut = data.rfind(b"\n", 0, i) + 1
    return max(20000, min(window, int((len(data) - cut) / BYTES_PER_TOKEN)))   # a full window compacts


def cmd_estimate(args):
    import copy
    import math
    state = setup_state(args)
    store = load_store(state)
    if args.review:
        P = store["prompts"]
        total = sum(prompt_bytes(p) for p in P.values())
        dig = sum(len(json.dumps(p.get("digest", {}), ensure_ascii=False).encode()) + 120 for p in P.values())
        nodes = sum(1 for _ in walk(store["tree"])) - 1
        cap = int(total * float(str(args.max_reread).rstrip("%")) / 100)
        pages = max(1, math.ceil(len(P) / 80))
        reads = int((dig + nodes * 200 * pages + cap) / BYTES_PER_TOKEN)
        writes = int(len(P) * 0.3 * 120 + nodes * 80)          # rough: ~30% of prompts touched
        ctx = args.context or 30000
        calls = pages * 3 + math.ceil(cap / 20000)
        base = args.sub_base if args.model else ctx
        billed = reads + sum(min(args.window, base + i * reads / max(calls, 1)) for i in range(calls))
        plan = {"id": "rv" + hashlib.sha1(f"{len(P)}|{args.max_reread}|{args.lift}".encode()).hexdigest()[:6],
                "items": len(P), "created": now_iso(), "approved": False, "kind": "review"}
        store["plan"] = plan
        save_store(state, store, "estimate", {"plan": plan["id"], "review": True}, touch=False)
        print(json.dumps({"plan_id": plan["id"], "review": {
            "prompts_reviewed": len(P), "nodes": nodes, "lift": args.lift,
            "digests_read_tokens": int(dig / BYTES_PER_TOKEN),
            "reread_cap": {"max_reread": args.max_reread, "bytes": cap, "tokens": int(cap / BYTES_PER_TOKEN)},
            "vs_full_rescan_tokens": int(sum(_item_bytes(p, args.chars, args.reply_chars) for p in P.values()) / BYTES_PER_TOKEN)},
            "tokens": {"model_reads_max": reads, "model_writes": writes, "billed_input_with_overhead": int(billed),
                       "running_context": base, "on": args.model or "this conversation"},
            "needs_approval": True,
            "accuracy": "rough; the re-read figure is a ceiling enforced in code, not an expectation"},
            ensure_ascii=False, indent=1))
        return
    src, files = resolve_scan_files(args, required=False)
    sim = copy.deepcopy(store)                      # dry run: nothing of this is saved
    new = 0
    if files:
        for f in files:
            register_source(f)
        new, _ = scan_files(sim, files, args)
    items = _backlog(sim)
    n = len(items)
    batches = math.ceil(n / args.limit) if n else 0
    nodes = sum(1 for _ in walk(sim["tree"])) - 1
    src_bytes = sum(_item_bytes(p, args.chars, args.reply_chars) for p in items)
    read_min = int(src_bytes / BYTES_PER_TOKEN) + batches * (2500 + nodes * 25)
    touched_nodes = min(nodes + n // 2, n * 3) if n else 0
    write = n * 110 + touched_nodes * 70 + batches * 300
    # running context re-sent on every model call: given, or measured from the live transcript
    ctx_src = "given"
    if args.context is None:
        cur = current_session(args)[1] if not (args.source or args.all or args.current_project) else None
        if cur:
            args.context, ctx_src = context_from_transcript(cur, args.window), "measured from the transcript"
        else:
            args.context, ctx_src = 30000, "default guess (pass --context)"
    calls = batches * 3 + (math.ceil(args.chat_turns / 4) if args.chat_turns else 0)
    # chat: reading new turns of the conversation record is itself a cost, unknown until read
    chat_lo = args.chat_turns * 1500
    chat_hi = args.chat_turns * 25000
    read_min += chat_lo
    per_batch = ((read_min - chat_lo) + write) / batches if batches else 0
    def grown(base, n_batches, per, window):
        """input billed over n_batches x 3 calls whose context starts at base and grows per batch."""
        return sum(3 * min(window, base + b * per) for b in range(n_batches))
    rd_calls = math.ceil(args.chat_turns / 4) if args.chat_turns else 0
    chat_step = chat_lo / rd_calls if rd_calls else 0
    billed_in = int(read_min + grown(args.context, batches, per_batch, args.window)
                    + sum(min(args.window, args.context + i * chat_step) for i in range(rd_calls)))
    minutes = batches * (0.8 + (write / max(batches, 1)) / 40 / 60) if batches else 0
    plan = {"id": _plan_id(items), "items": n, "created": now_iso(), "approved": False}
    out = {
        "plan_id": plan["id"],
        "scope": {"files": len(files), "new_prompts_found": new,
                  "already_in_tree": len(store["prompts"]) - sum(1 for p in items if p["id"] in store["prompts"])},
        "work": {"prompts_to_classify_and_summarize": n, "batches": batches,
                 "originals_to_read_bytes": src_bytes},
        "tokens": {"model_reads_min": read_min, "model_writes": write,
                   "billed_input_with_agent_overhead": billed_in,
                   "running_context": {"tokens": args.context, "source": ctx_src},
                   "note": f"overhead: ~{args.context:,} tokens of running context re-sent on each of "
                           f"{calls} calls; prompt caching usually bills most of that at a reduced rate"},
        "time_minutes": {"low": round(minutes * 0.7, 1), "high": round(minutes * 1.6 + 0.5, 1)},
        "needs_approval": n > FREE_ITEMS,
    }
    if args.model:
        # Way 2: the heavy work runs in sub-agents on another model. Each sub-agent starts with its
        # own base context (instructions + tools, measured ~60k) instead of this conversation,
        # handles up to --chunk batches, and its context grows by the batches it has done.
        S = max(1, math.ceil(batches / args.chunk)) if (batches or args.chat_turns) else 0
        sub_in, left = read_min, batches
        for _ in range(S):
            c = min(args.chunk, left)
            left -= c
            sub_in += grown(args.sub_base, c, per_batch, args.window)
        sub_in += sum(args.sub_base + i * chat_step for i in range(rd_calls))   # chat reading
        main_in = 2 * S * args.context                  # spawn + read each sub-agent's short report
        total = int(sub_in + main_in)
        out["with_subagent"] = {
            "model": args.model, "subagents": S, "batches_per_subagent": args.chunk,
            "subagent_input": int(sub_in), "main_conversation_input": int(main_in), "total_input": total,
            "in_this_conversation_input": billed_in,
            "saving": f"{100 * (1 - total / billed_in):.0f}%" if billed_in else None,
            "note": f"sub-agent base context ~{args.sub_base:,} tokens each; the summaries' quality "
                    f"depends on {args.model}"}
        if args.effort:
            out["with_subagent"]["effort"] = args.effort
            out["with_subagent"]["effort_note"] = (
                "reasoning tokens are billed as output and are not in these figures: lower effort is "
                "faster and cheaper, higher effort thinks longer and costs more; the size of the "
                "difference is not known in advance")
        if args.chat_turns:
            out["with_subagent"]["chat_reading_high_extra"] = chat_hi - chat_lo
    if args.chat_turns:
        out["chat_reading"] = {"new_turns": args.chat_turns, "tokens_low": chat_lo,
                               "tokens_high": chat_hi,
                               "note": "≈1.5k tokens per conversational turn, up to ≈25k per turn with tool "
                                       "work (code, commands); unknown until read, so the range is wide"}
        out["tokens"]["billed_input_high_if_tool_heavy"] = billed_in - chat_lo + chat_hi
        out["needs_approval"] = out["needs_approval"] or args.chat_turns > 6
    if args.price_in is not None and args.price_out is not None:
        lo = read_min / 1e6 * args.price_in + write / 1e6 * args.price_out
        hi = billed_in / 1e6 * args.price_in + write / 1e6 * args.price_out
        out["cost_usd"] = {"low": round(lo, 2), "high": round(hi, 2),
                           "prices_per_mtok": {"in": args.price_in, "out": args.price_out}}
    else:
        out["cost_usd"] = None
    out["accuracy"] = "rough: token counts ±40% (language mix), time and cost depend on model and plan"
    store["plan"] = plan
    save_store(state, store, "estimate", {"plan": plan["id"], "items": n}, touch=False)
    print(json.dumps(out, ensure_ascii=False, indent=1))


def cmd_approve(args):
    state = setup_state(args)
    store = load_store(state)
    plan = store.get("plan") or {}
    if plan.get("id") != args.plan_id:
        raise SystemExit(f"no current plan {args.plan_id}; run estimate first (current: {plan.get('id')})")
    plan["approved"] = True
    plan["approved_at"] = now_iso()
    save_store(state, store, "approve", {"plan": plan["id"]}, touch=False)
    print(json.dumps({"approved": plan["id"], "items": plan["items"]}))


def require_approval(store):
    """Gate for anything that feeds originals to the model."""
    items = _backlog(store)
    if len(items) <= FREE_ITEMS:
        return
    plan = store.get("plan") or {}
    if plan.get("approved") and len(items) <= plan.get("items", 0) + FREE_ITEMS:
        return
    raise SystemExit(f"[approval required] {len(items)} prompts are waiting to be read and summarized. "
                     f"Run `estimate`, show it to the user, and after they approve run `approve <plan_id>`.")


# --------------------------------------------------------------------------
# review: a (stronger) model re-organizes the tree from the digests; originals are re-read
# only for suspects, under a hard byte cap
# --------------------------------------------------------------------------
_GENERIC = re.compile(r"^(discussed|talked about|question about|asked about|דנו|דיון|שאלה על|שאל על)\b", re.I)


def suspicion(p):
    """(score, reasons) for a prompt's digest, from signals that need no original."""
    d = p.get("digest") or {}
    r = p.get("reply") or {}
    pb = p.get("bytes") or len(p.get("text", "").encode("utf-8"))
    rb = r.get("bytes") or len(r.get("text", "").encode("utf-8"))
    dl = len((d.get("prompt", "") + d.get("reply", "")).encode("utf-8"))
    sc, why = 0, []
    if not d:
        return 5, ["no digest"]
    if pb + rb > 4000 and dl < (pb + rb) * 0.01:
        sc += 3; why.append(f"thin: {dl} B digest for {pb + rb:,} B of source")
    if rb > 1500 and len(d.get("reply", "")) < 25:
        sc += 2; why.append("reply outcome missing")
    if _GENERIC.search(d.get("prompt", "").strip()) or _GENERIC.search(d.get("reply", "").strip()):
        sc += 1; why.append("generic wording")
    if p.get("homeless"):
        sc += 1; why.append("has homeless parts")
    return sc, why


def cmd_review(args):
    state = setup_state(args)
    store = load_store(state)
    P = store["prompts"]
    total = sum(prompt_bytes(p) for p in P.values())
    pct = float(str(args.max_reread).rstrip("%"))
    rv = store.get("review") or {}
    if args.done:
        rv["active"] = False
        rv["closed"] = now_iso()
        store["review"] = rv
        save_store(state, store, "review-done", {"used_bytes": rv.get("used_bytes", 0)}, touch=False)
        print(json.dumps({"review": "closed", "reread_bytes": rv.get("used_bytes", 0),
                          "budget_bytes": rv.get("budget_bytes", 0)}))
        return
    if not rv.get("active"):
        plan = store.get("plan") or {}
        if not (plan.get("kind") == "review" and plan.get("approved")):
            raise SystemExit("[approval required] a review needs an approved estimate: run "
                             "`estimate --review --max-reread … --lift …`, show it, then `approve <plan_id>`.")
        rv = {"active": True, "started": now_iso(), "model": args.model or "", "lift": args.lift,
              "pct": pct, "budget_bytes": int(total * pct / 100), "used_bytes": 0, "read": []}
        store["review"] = rv
        save_store(state, store, "review-start", {"pct": pct, "lift": args.lift}, touch=False)
    idx = index_nodes(store["tree"])
    lm = link_map(store["tree"])
    rows = []
    for p in sorted(P.values(), key=lambda p: (p["time"], p["n"])):
        sc, why = suspicion(p)
        node = idx.get(p.get("node"))
        rows.append({"id": p["id"], "date": p["time"][:10], "path": list(node[1]) if node else None,
                     "digest": p.get("digest", {}), "by": (p.get("digest") or {}).get("by", ""),
                     "bytes": prompt_bytes(p),
                     "links": [list(x[1]) for x in lm.get(p["id"], [])],
                     "homeless": p.get("homeless", []), "suspicion": sc, "why": why})
    page = rows[args.offset: args.offset + args.limit]
    suspects = sorted((r for r in rows if r["suspicion"] > 0), key=lambda r: -r["suspicion"])
    print(json.dumps({
        "review": {"lift": rv["lift"], "reread_budget_bytes": rv["budget_bytes"],
                   "reread_used_bytes": rv["used_bytes"], "max_reread": f"{rv['pct']}%",
                   "total_bytes": total},
        "tree_outline": outline_lines(store, show_ids=False),
        "prompts": page, "page": {"offset": args.offset, "limit": args.limit, "total": len(rows)},
        "suspects_ranked": [{"id": r["id"], "suspicion": r["suspicion"], "why": r["why"], "bytes": r["bytes"]}
                            for r in suspects[:50]],
    }, ensure_ascii=False, indent=1))


def charge_reread(store, ids):
    """Count originals read during an active review against the cap; refuse past it."""
    rv = store.get("review") or {}
    if not rv.get("active"):
        return ids
    P = store["prompts"]
    ok = []
    for i in ids:
        if i in rv["read"]:
            ok.append(i); continue
        b = prompt_bytes(P[i])
        if rv["used_bytes"] + b > rv["budget_bytes"]:
            raise SystemExit(f"[reread cap] reading {i} ({b:,} B) would pass the review cap "
                             f"({rv['used_bytes']:,}/{rv['budget_bytes']:,} B = {rv['pct']}% of the source). "
                             f"Stop re-reading; work from the digests, or ask the user to raise --max-reread.")
        rv["used_bytes"] += b
        rv["read"].append(i)
        ok.append(i)
    return ok


def cmd_reread(args):
    state = setup_state(args)
    store = load_store(state)
    if not (store.get("review") or {}).get("active"):
        raise SystemExit("no active review; start one with `review`")
    ids = [i for i in args.ids if i in store["prompts"]]
    ids = charge_reread(store, ids)
    out = [fetch_prompt(store, i) for i in ids]
    for o in out:
        o["prompt"], o["reply"] = for_model(args, o["prompt"]), for_model(args, o["reply"])
    save_store(state, store, "reread", {"ids": ids}, touch=False)
    rv = store["review"]
    print(json.dumps({"reread_used_bytes": rv["used_bytes"], "reread_budget_bytes": rv["budget_bytes"],
                      "originals": out}, ensure_ascii=False, indent=1))


# --------------------------------------------------------------------------
# generic JSON ingest (chat mode)
# --------------------------------------------------------------------------
def cmd_ingest_json(args):
    state = setup_state(args)
    store = load_store(state)
    remember_source(store, args.file, exact=True)
    with open(args.file, "r", encoding="utf-8") as f:
        data = json.load(f)
    items, events = (data, []) if isinstance(data, list) else (data.get("prompts", []), data.get("events", []))
    added = 0
    for i, it in enumerate(items):
        text = (it.get("text") or "").strip()
        if not text:
            continue
        sid = it.get("session") or current_session(args)[0]
        ts = it.get("time") or it.get("timestamp") or ""
        pid = it.get("id") or hashlib.sha1((sid + "|" + ts + "|" + text[:500]).encode()).hexdigest()[:16]
        sess = store["sessions"].setdefault(sid, {"title": it.get("session_title", ""), "cwd": "",
                                                  "first": ts, "last": ts, "source": "chat"})
        if it.get("session_title"):
            sess["title"] = it["session_title"]
        if ts:
            sess["first"] = min(sess["first"] or ts, ts)
            sess["last"] = max(sess["last"] or ts, ts)
        reply = it.get("reply") or ""
        if args.reply_chars:
            reply = reply[: args.reply_chars]
        if pid in store["prompts"]:
            old = store["prompts"][pid]["reply"]
            if len(reply) > len(old.get("text", "")):       # a fuller original replaces an excerpt
                old["text"] = reply
            if it.get("steps") and not old.get("steps"):
                old["steps"] = it["steps"][:300]
                old["tools"] = it.get("tools") or old.get("tools", {})
            if it.get("kind"):
                store["prompts"][pid]["kind"] = it["kind"]
            continue
        store["prompts"][pid] = {
            "id": pid, "session": sid, "time": ts, "text": text, "kind": it.get("kind", "prompt"),
            "images": 0, "n": it.get("n", len(store["prompts"]) + 1), "segment": it.get("segment", 1),
            "cwd": "", "branch": "", "cc_version": "", "source": it.get("source", "chat"),
            "reply": {"model": it.get("model", ""), "tools": it.get("tools", {}), "steps": it.get("steps", [])[:300],
                      "text": reply, "turns": 0, "tokens_in": 0, "tokens_out": 0, "end": ""},
            "node": None,
        }
        if it.get("model_switch"):
            store["prompts"][pid]["model_switch"] = it["model_switch"]
        added += 1
    known = {(e.get("kind"), e.get("time"), e.get("detail", "")[:80]) for e in store["events"]}
    for e in events:
        k = (e.get("kind"), e.get("time"), (e.get("detail") or "")[:80])
        if k not in known:
            store["events"].append({"kind": e.get("kind", "note"), "time": e.get("time", ""),
                                    "session": e.get("session", ""), "segment": e.get("segment", 1),
                                    "detail": e.get("detail", "")})
    save_store(state, store, "ingest-json", {"file": args.file, "new_prompts": added})
    pend = sum(1 for p in store["prompts"].values() if not p.get("node"))
    print(json.dumps({"state": state, "new_prompts": added, "events": len(store["events"]),
                      "total_prompts": len(store["prompts"]), "pending": pend}))


# --------------------------------------------------------------------------
# tree helpers
# --------------------------------------------------------------------------
def norm(s):
    return re.sub(r"\s+", " ", (s or "").strip()).casefold()


def find_child(node, title):
    for c in node["children"]:
        if norm(c["title"]) == norm(title):
            return c
    return None


def ensure_path(tree, path):
    node = tree
    for title in path:
        c = find_child(node, title)
        if not c:
            c = {"id": "n" + _uuid.uuid4().hex[:8], "title": title.strip(), "desc": "",
                 "children": [], "prompts": []}
            node["children"].append(c)
        node = c
    return node


def get_path(tree, path):
    node = tree
    for title in path:
        node = find_child(node, title)
        if node is None:
            return None
    return node


def walk(node, path=()):
    yield node, path
    for c in node["children"]:
        yield from walk(c, path + (c["title"],))


def index_nodes(tree):
    return {n["id"]: (n, p) for n, p in walk(tree)}


def detach_prompt(store, pid):
    idx = index_nodes(store["tree"])
    nid = store["prompts"][pid].get("node")
    if nid and nid in idx:
        lst = idx[nid][0]["prompts"]
        if pid in lst:
            lst.remove(pid)


def prune_empty(node):
    node["children"] = [c for c in node["children"] if (prune_empty(c) or True)
                        and (c["children"] or c["prompts"] or c.get("links"))]
    return node


def link_map(tree):
    """pid -> [(node, path, share, digest)] for every secondary topic link."""
    m = {}
    for n, path in walk(tree):
        for l in n.get("links", []):
            m.setdefault(l["id"], []).append((n, path, l.get("share", 0), l.get("digest", "")))
    return m


def subtree_all(node):
    """ids in the subtree, primary or linked (distinct)."""
    out = []
    seen = set()
    for n, _ in walk(node):
        for i in n["prompts"] + [l["id"] for l in n.get("links", [])]:
            if i not in seen:
                seen.add(i); out.append(i)
    return out


def node_bytes(store, node, lm=None):
    """bytes of a subtree without double counting: the primary leaf keeps what its links don't take."""
    P = store["prompts"]
    lm = lm if lm is not None else link_map(store["tree"])
    total = 0.0
    for n, _ in walk(node):
        for i in n["prompts"]:
            if i in P:
                total += prompt_bytes(P[i]) * (1 - sum(x[2] for x in lm.get(i, [])))
        for l in n.get("links", []):
            if l["id"] in P:
                total += prompt_bytes(P[l["id"]]) * l.get("share", 0)
    return int(total)


def subtree_ids(node):
    out = []
    for n, _ in walk(node):
        out.extend(n["prompts"])
    return out


def prompt_bytes(p):
    r = p.get("reply") or {}
    pb = p.get("bytes") or len(p.get("text", "").encode("utf-8"))
    rb = r.get("bytes") or len(r.get("text", "").encode("utf-8"))
    return pb + rb


def stale_nodes(store, detail=True):
    """Nodes whose digest is older than their content. Each entry carries what a new digest is
    written from: the digests of its child nodes and of its own prompts (deepest first)."""
    P = store["prompts"]
    out = []
    for n, path in walk(store["tree"]):
        if n["id"] == "root":
            continue
        c = len(subtree_all(n))
        if n.get("digest_n") != c:
            e = {"path": list(path), "prompts": c, "old_digest": n.get("digest", "")}
            if detail:
                e["children"] = [{"title": ch["title"], "digest": ch.get("digest", ""),
                                  "stale": ch.get("digest_n") != len(subtree_all(ch))} for ch in n["children"]]
                e["own_links"] = [{"id": l["id"], "contribution": l.get("digest", "")} for l in n.get("links", [])][-25:]
                e["own_prompts"] = [{"id": i, "prompt": (P[i].get("digest") or {}).get("prompt", ""),
                                     "reply": (P[i].get("digest") or {}).get("reply", "")}
                                    for i in n["prompts"][-25:] if i in P]
            out.append(e)
    out.sort(key=lambda e: -len(e["path"]))     # deepest first: a parent is written from fresh children
    return out


def human(n):
    for u in ("B", "KB", "MB"):
        if n < 1024 or u == "MB":
            return f"{n:.0f} {u}" if u == "B" else f"{n:.1f} {u}"
        n /= 1024


def outline_lines(store, show_ids=False):
    P = store["prompts"]
    lines = []
    lm = link_map(store["tree"])
    for n, path in walk(store["tree"]):
        if n["id"] == "root":
            continue
        ids = subtree_all(n)
        times = sorted(P[i]["time"] for i in ids if i in P and P[i]["time"])
        rng = f"{times[0][:10]}..{times[-1][:10]}" if times else ""
        d = f" — {n['desc']}" if n.get("desc") else ""
        size = human(node_bytes(store, n, lm))
        lines.append("  " * (len(path) - 1) + f"- {n['title']} [{len(ids)} · {size}] {rng}{d}"
                     + (f" ({n['id']})" if show_ids else ""))
    return lines


# --------------------------------------------------------------------------
# pending / assign / outline / reset
# --------------------------------------------------------------------------
def cmd_pending(args):
    state = setup_state(args)
    store = load_store(state)
    require_approval(store)
    P = store["prompts"]
    idx = index_nodes(store["tree"])
    todo = sorted((p for p in P.values() if not p.get("node") or not p.get("digest")),
                  key=lambda p: (p["time"], p["n"]))
    batch = todo[: args.limit]
    items = []
    for p in batch:
        o = fetch_prompt(store, p["id"])
        it = {"id": p["id"], "date": p["time"][:16].replace("T", " "), "kind": p["kind"],
              "needs": ("classify+digest" if not p.get("node") else "digest"),
              "prompt": short(for_model(args, o["prompt"]), args.chars),
              "reply": short(for_model(args, o["reply"]), args.reply_chars)}
        if p.get("node") and p["node"] in idx:
            it["path"] = list(idx[p["node"]][1])
        items.append(it)
    print(json.dumps({
        "pending_total": len(todo), "in_this_batch": len(batch), "min_depth": MIN_DEPTH,
        "tree_outline": outline_lines(store),
        "prompts": items,
        "stale_node_digests": stale_nodes(store)[: args.limit],
    }, ensure_ascii=False, indent=1))


def short(s, n):
    s = re.sub(r"\s+", " ", s).strip()
    return s if len(s) <= n else s[: n - 1] + "…"


def lift_scope(primary_path, lift):
    """Ancestor path whose subtree may receive links: N levels above the primary leaf."""
    if lift in ("no", None) or (isinstance(lift, int) and lift >= len(primary_path)):
        return []
    return list(primary_path[: len(primary_path) - int(lift)])


def apply_links(store, jobs, lift):
    """Topic links: an exchange keeps its primary leaf and may also belong to other leaves,
    each with a topic-specific digest and a size share. Targets must lie inside the lift scope."""
    errors = []
    tree, P = store["tree"], store["prompts"]
    if lift not in ("no",):
        try:
            lift = int(lift)
        except Exception:
            return [f"bad lift value {lift!r}"]
    idx = index_nodes(tree)
    for a in jobs:
        pid = a["id"]
        if not P[pid].get("node") or P[pid]["node"] not in idx:
            errors.append(f"{pid}: links need a primary leaf first"); continue
        primary = list(idx[P[pid]["node"]][1])
        for n, _ in walk(tree):                      # links given = the full new set
            if n.get("links"):
                n["links"] = [l for l in n["links"] if l["id"] != pid]
        P[pid]["homeless"] = [h for h in a.get("homeless", []) if isinstance(h, dict)]
        links = a.get("links", [])
        if links and lift == 0:
            errors.append(f"{pid}: lift is 0 (no splitting); links ignored")
            continue
        scope = lift_scope(primary, lift)
        total = 0.0
        for l in links:
            path = [x for x in l.get("path", []) if str(x).strip()]
            node = get_path(tree, path)
            if node is None or node["children"]:
                errors.append(f"{pid}: link target is not an existing leaf {path}"); continue
            if path == primary:
                continue
            if path[: len(scope)] != scope:
                errors.append(f"{pid}: {path} is outside the lift-{lift} scope {scope or ['(root)']}"); continue
            share = max(0.0, min(0.9, float(l.get("share", 0.2))))
            if total + share > 0.9:
                share = max(0.0, 0.9 - total)
            total += share
            node.setdefault("links", []).append({"id": pid, "digest": l.get("digest", ""), "share": round(share, 3)})
    return errors


def cmd_assign(args):
    state = setup_state(args)
    store = load_store(state)
    with open(args.file, "r", encoding="utf-8") as f:
        spec = json.load(f)
    tree, P = store["tree"], store["prompts"]
    errors, done, ops_done = [], 0, 0

    link_jobs = []
    for a in spec.get("assign", []):
        pid, path = a.get("id"), [x for x in a.get("path", []) if str(x).strip()]
        if pid not in P:
            errors.append(f"unknown prompt id {pid}"); continue
        if isinstance(a.get("digest"), dict):
            P[pid]["digest"] = {"prompt": a["digest"].get("prompt", ""), "reply": a["digest"].get("reply", "")}
            if spec.get("model"):
                P[pid]["digest"]["by"] = spec["model"]
        if "links" in a or "homeless" in a:
            link_jobs.append(a)
        if not path:
            if a.get("digest") or "links" in a or "homeless" in a:
                done += 1
            else:
                errors.append(f"{pid}: no path and no digest")
            continue
        if len(path) < MIN_DEPTH:
            errors.append(f"{pid}: path depth {len(path)} < {MIN_DEPTH}"); continue
        detach_prompt(store, pid)
        node = ensure_path(tree, path)
        if pid not in node["prompts"]:
            node["prompts"].append(pid)
        P[pid]["node"] = node["id"]
        done += 1
    lift = spec.get("lift", 0)
    if (store.get("review") or {}).get("active"):
        lift = store["review"]["lift"]                 # the user's --lift for this review
    errors += apply_links(store, link_jobs, lift)
    for op in spec.get("ops", []):
        kind = op.get("op")
        node = get_path(tree, op.get("path", []))
        if node is None:
            errors.append(f"op {kind}: path not found {op.get('path')}")
            continue
        if kind == "rename":
            node["title"] = op["title"].strip(); ops_done += 1
        elif kind == "describe":
            node["desc"] = op.get("desc", ""); ops_done += 1
        elif kind == "move":   # move node under new parent path (merges on title clash)
            parent_path = op["path"][:-1]
            parent = get_path(tree, parent_path)
            dest = ensure_path(tree, op["to"])
            parent["children"].remove(node)
            clash = find_child(dest, node["title"])
            if clash:
                merge_into(clash, node)
            else:
                dest["children"].append(node)
            ops_done += 1
        elif kind == "merge":  # merge node into another existing path
            target = ensure_path(tree, op["into"])
            parent = get_path(tree, op["path"][:-1])
            parent["children"].remove(node)
            merge_into(target, node)
            for pid in subtree_ids(target):
                P[pid]["node"] = None
            ops_done += 1
        else:
            errors.append(f"unknown op {kind}")
    # re-sync node pointers after structural ops
    for n, _ in walk(tree):
        for pid in n["prompts"]:
            if pid in P:
                P[pid]["node"] = n["id"]

    for d in spec.get("describe", []):
        node = get_path(tree, d.get("path", []))
        if node:
            node["desc"] = d.get("desc", "")
    prune_empty(tree)
    for d in spec.get("digests", []):          # node digests: summary of everything below
        node = get_path(tree, d.get("path", []))
        if node is None:
            errors.append(f"digest: path not found {d.get('path')}"); continue
        node["digest"] = d.get("text", "")
        node["digest_n"] = len(subtree_all(node))
        if spec.get("model"):
            node["digest_by"] = spec["model"]
    for n, _ in walk(tree):
        n["prompts"].sort(key=lambda i: P[i]["time"] if i in P else "")
    save_store(state, store, "assign", {"assigned": done, "ops": ops_done, "errors": len(errors)})
    pend = sum(1 for p in P.values() if not p.get("node") or not p.get("digest"))
    print(json.dumps({"assigned": done, "ops": ops_done, "errors": errors, "pending": pend,
                      "stale_node_digests": len(stale_nodes(store))},
                     ensure_ascii=False, indent=1))


def depth_below(node):
    return 0 if not node["children"] else 1 + max(depth_below(c) for c in node["children"])


def merge_into(target, src):
    target["prompts"].extend(p for p in src["prompts"] if p not in target["prompts"])
    have = {l["id"] for l in target.get("links", [])}
    target.setdefault("links", []).extend(l for l in src.get("links", []) if l["id"] not in have)
    for c in src["children"]:
        t = find_child(target, c["title"])
        if t:
            merge_into(t, c)
        else:
            target["children"].append(c)


def cmd_outline(args):
    state = setup_state(args)
    store = load_store(state)
    lines = outline_lines(store, args.ids)
    if args.prompts:
        P = store["prompts"]
        out = []
        for n, path in walk(store["tree"]):
            if n["id"] == "root":
                continue
            ind = "  " * (len(path) - 1)
            out.append(f"{ind}- {n['title']}")
            for pid in n["prompts"]:
                p = P[pid]
                out.append(f"{ind}    · {p['time'][:16].replace('T', ' ')}  {short(p['text'], 90)}")
        lines = out
    print("\n".join(lines) if lines else "(tree is empty)")


def cmd_reset(args):
    state = setup_state(args)
    store = load_store(state)
    store["tree"] = new_tree()
    for p in store["prompts"].values():
        p["node"] = None
    save_store(state, store, "reset-tree", None)
    print(json.dumps({"reset": True, "pending": len(store["prompts"])}))


def cmd_status(args):
    state = setup_state(args)
    store = load_store(state)
    P = store["prompts"]
    times = sorted(p["time"] for p in P.values() if p["time"])
    leaves = [n for n, _ in walk(store["tree"]) if not n["children"] and n["id"] != "root"]
    print(json.dumps({
        "state": state, "prompts": len(P), "sessions": len(store["sessions"]),
        "pending": sum(1 for p in P.values() if not p.get("node")),
        "undigested": sum(1 for p in P.values() if not p.get("digest")),
        "links": sum(len(n.get("links", [])) for n, _ in walk(store["tree"])),
        "homeless_parts": sum(len(p.get("homeless", [])) for p in P.values()),
        "stale_node_digests": len(stale_nodes(store)),
        "text_stored": sum(1 for p in P.values() if p.get("text")),
        "nodes": sum(1 for _ in walk(store["tree"])) - 1, "leaves": len(leaves),
        "from": times[0] if times else None, "to": times[-1] if times else None,
        "updated": store["updated"], "files_tracked": len(store["cursors"]),
    }, ensure_ascii=False, indent=1))


# --------------------------------------------------------------------------
# render / import
# --------------------------------------------------------------------------
def build_html(store, title):
    with open(TEMPLATE, "r", encoding="utf-8") as f:
        tpl = f.read()
    payload = json.dumps(store, ensure_ascii=False).replace("</", "<\\/")
    return tpl.replace("/*__STM_DATA__*/null", payload).replace("__STM_TITLE__", title)


def cmd_render(args):
    state = setup_state(args)
    store = load_store(state)
    out = _real(args.out or os.path.join(state, "session-tree.html"))
    ALLOWED_WRITE_ROOTS.add(os.path.dirname(out))
    html = build_html(store, args.title)
    safe_write(out, html)
    print(json.dumps({"html": out, "bytes": len(html.encode()),
                      "originals_embedded": sum(1 for p in store["prompts"].values() if p.get("text"))}))
    if args.open:
        import webbrowser
        webbrowser.open("file://" + out)


def cmd_import_html(args):
    """Restore state from a rendered viewer (.html) or a saved store (.json).
    --if-newer: only when the file's state is newer than the current one (local sync)."""
    state = setup_state(args)
    register_source(args.file, exact=True)
    with open(args.file, "r", encoding="utf-8") as f:
        raw = f.read()
    if args.file.endswith(".json"):
        store = json.loads(raw)
    else:
        m = re.search(r'<script id="stm-data" type="application/json">(.*?)</script>', raw, re.S)
        if not m:
            raise SystemExit("no embedded state found in this HTML")
        store = json.loads(m.group(1).replace("<\\/", "</"))
    exists = os.path.exists(store_path(state))
    if exists and args.if_newer:
        cur = load_store(state)
        if store.get("updated", "") <= cur.get("updated", ""):
            print(json.dumps({"imported": False, "reason": "current state is as new or newer",
                              "current": cur.get("updated"), "file": store.get("updated")}))
            return
    elif exists and not args.force:
        raise SystemExit("state already exists; use --force or --if-newer")
    save_store(state, store, "import", {"file": args.file}, touch=False)   # keep the content's own time
    print(json.dumps({"imported": True, "prompts": len(store.get("prompts", {})), "updated": store.get("updated")}))


# --------------------------------------------------------------------------
def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--state", help="state dir (default ~/.claude/session-tree/<session-id>)")
    ap.add_argument("--session", help="session id (default: the current session, $CLAUDE_CODE_SESSION_ID)")
    ap.add_argument("--all", action="store_true", help="all sessions in ~/.claude/projects (explicit request only)")
    ap.add_argument("--session-only", action="store_true",
                    help="only this conversation (its linked files and same-title Desktop files), not the whole project folder")
    ap.add_argument("--keep-code", action="store_true",
                    help="send code blocks to the model too (default: replaced by '[code: lang, N lines]')")
    sp = ap.add_subparsers(dest="cmd", required=True)

    s = sp.add_parser("scan")
    s.add_argument("--source", help="explicit dir or .jsonl file (default: current session's file)")
    s.add_argument("--with", dest="with_", action="append", metavar="ID|FILE",
                   help="add a transcript you know belongs to this conversation (session id, file name or path)")
    s.add_argument("--no-same-title", action="store_true",
                   help="do not add transcripts that carry the same Claude Desktop conversation title")
    s.add_argument("--current-project", action="store_true", help="all sessions of this cwd's project")
    s.add_argument("--include-subagents", action="store_true")
    s.add_argument("--no-lineage", action="store_true", help="ignore earlier transcripts this session continues from")
    s.add_argument("--reply-chars", type=int, default=0, help="cap stored reply text (0 = full reply)")
    s.add_argument("--store-text", action="store_true",
                   help="also copy prompt/reply text into the state (default: pointers only)")
    s.set_defaults(fn=cmd_scan)

    s = sp.add_parser("estimate", help="dry run: tokens, time and cost of the work, before any of it is done")
    s.add_argument("--source"); s.add_argument("--current-project", action="store_true")
    s.add_argument("--include-subagents", action="store_true"); s.add_argument("--no-lineage", action="store_true")
    s.add_argument("--with", dest="with_", action="append", metavar="ID|FILE")
    s.add_argument("--no-same-title", action="store_true")
    s.add_argument("--limit", type=int, default=40, help="prompts per batch (default %(default)s): one batch = one model call / sub-agent unit"); s.add_argument("--chars", type=int, default=1200, help="max characters of each prompt sent to the model (default %(default)s)")
    s.add_argument("--reply-chars", type=int, default=1500, help="max characters of each reply sent to the model (default %(default)s)")
    s.add_argument("--context", type=int, default=None,
                   help="running context tokens re-sent per model call (default: measured from the live "
                        "transcript in Claude Code; pass your own estimate in chat)")
    s.add_argument("--chat-turns", type=int, default=0, help="chat: new conversation turns still to be read")
    s.add_argument("--window", type=int, default=200000, help="context window cap for the measured context")
    s.add_argument("--model", help="way 2: estimate running the work in sub-agents on this model too")
    s.add_argument("--chunk", type=int, default=3, help="batches per sub-agent")
    s.add_argument("--review", action="store_true", help="estimate a review pass instead of a build")
    s.add_argument("--max-reread", default="10%", help="review: cap on originals re-read, %% of source bytes")
    s.add_argument("--lift", default="0", help="review: link scope in levels above the leaf (0..N or no)")
    s.add_argument("--effort", choices=["low", "medium", "high", "xhigh", "max"],
                   help="way 2: reasoning effort passed to each sub-agent")
    s.add_argument("--sub-base", type=int, default=60000, help="a sub-agent's own base context (tokens)")
    s.add_argument("--price-in", type=float, help="USD per million input tokens")
    s.add_argument("--price-out", type=float, help="USD per million output tokens")
    s.set_defaults(fn=cmd_estimate, store_text=False)

    s = sp.add_parser("review", help="a reviewing model re-organizes the tree from the digests")
    s.add_argument("--model", default=""); s.add_argument("--max-reread", default="10%")
    s.add_argument("--lift", default="0", help="0..N levels above the leaf, or no (whole tree)")
    s.add_argument("--offset", type=int, default=0); s.add_argument("--limit", type=int, default=80, help="prompts per batch (default %(default)s): one batch = one model call / sub-agent unit")
    s.add_argument("--done", action="store_true", help="close the review")
    s.set_defaults(fn=cmd_review)

    s = sp.add_parser("reread", help="review only: read originals, counted against the cap")
    s.add_argument("ids", nargs="+"); s.set_defaults(fn=cmd_reread)

    s = sp.add_parser("approve", help="record the user's approval of an estimate"); s.add_argument("plan_id")
    s.set_defaults(fn=cmd_approve)

    s = sp.add_parser("ingest-json"); s.add_argument("file")
    s.add_argument("--reply-chars", type=int, default=0, help="max characters of each reply sent to the model (default %(default)s)")
    s.set_defaults(fn=cmd_ingest_json)

    s = sp.add_parser("pending"); s.add_argument("--limit", type=int, default=40, help="prompts per batch (default %(default)s): one batch = one model call / sub-agent unit")
    s.add_argument("--chars", type=int, default=1200, help="max characters of each prompt sent to the model (default %(default)s)"); s.add_argument("--reply-chars", type=int, default=1500, help="max characters of each reply sent to the model (default %(default)s)")
    s.set_defaults(fn=cmd_pending)

    s = sp.add_parser("fetch", help="print original prompt+reply by id or tree path (read-only)")
    s.add_argument("ids", nargs="*"); s.add_argument("--path", help='e.g. "A/B/C"')
    s.set_defaults(fn=cmd_fetch)

    s = sp.add_parser("diagnose", help="read-only: which files make up this session, missing parts, retention")
    s.add_argument("--find", help="text from an old message (e.g. copied from the app): which transcript holds it")
    s.set_defaults(fn=cmd_diagnose)

    s = sp.add_parser("verify", help="prove sources are unchanged (sha256 of the already-read prefix)")
    s.set_defaults(fn=cmd_verify)

    s = sp.add_parser("serve", help="local read-only viewer that opens originals from the source")
    s.add_argument("--port", type=int, default=0); s.add_argument("--no-open", action="store_true")
    s.add_argument("--title", default="Session history"); s.set_defaults(fn=cmd_serve)

    s = sp.add_parser("assign"); s.add_argument("file"); s.set_defaults(fn=cmd_assign)

    s = sp.add_parser("outline"); s.add_argument("--ids", action="store_true")
    s.add_argument("--prompts", action="store_true"); s.set_defaults(fn=cmd_outline)

    s = sp.add_parser("render"); s.add_argument("--out"); s.add_argument("--open", action="store_true")
    s.add_argument("--title", default="Session history"); s.set_defaults(fn=cmd_render)

    s = sp.add_parser("hook", help="explicit opt-in: install/remove the auto-collect + auto-recall hook")
    s.add_argument("action", choices=["on", "off", "status"])
    s.add_argument("--scope", choices=["local", "project", "user"], default="local",
                   help="local = .claude/settings.local.json (default), project = .claude/settings.json, user = ~/.claude/settings.json")
    s.add_argument("--k", type=int, default=3); s.add_argument("--budget", type=int, default=8000)
    s.add_argument("--pending-note", type=int, default=5)
    s.add_argument("--no-recall", dest="recall", action="store_false"); s.set_defaults(fn=cmd_hook)

    s = sp.add_parser(HOOK_MARK, help="(called by Claude Code) collect new prompts, recall relevant originals")
    s.add_argument("--k", type=int, default=3); s.add_argument("--budget", type=int, default=8000)
    s.add_argument("--pending-note", type=int, default=5); s.add_argument("--skip-recent", type=int, default=3)
    s.add_argument("--no-recall", dest="recall", action="store_false"); s.set_defaults(fn=cmd_hook_run)

    s = sp.add_parser("reset-tree"); s.set_defaults(fn=cmd_reset)
    s = sp.add_parser("status"); s.set_defaults(fn=cmd_status)
    for name in ("import-html", "import-state"):
        s = sp.add_parser(name, help="restore state from a viewer .html or a store .json")
        s.add_argument("file"); s.add_argument("--force", action="store_true")
        s.add_argument("--if-newer", action="store_true"); s.set_defaults(fn=cmd_import_html)

    args = ap.parse_args()
    args.fn(args)


if __name__ == "__main__":
    main()
