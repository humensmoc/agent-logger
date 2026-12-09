#!/usr/bin/env python3
"""Zero-read single-call turn logger for agent-logger.

Writes turns into a single daily Markdown file `<log_root>/YYYY/MM/YYYY-MM-DD.md`
grouped by session (`## <native title>` ordered by start time, `### N | HH:mm | ...` inside).
New turns belonging to an earlier session are inserted in-place at the end of that
session block. Cross-day sessions are sliced per day with bidirectional Obsidian
wikilinks. Native model, session title, and Antigravity `@[Quote]` expansions are
resolved automatically from local client stores. Locks live in
`~/.agent-logger/locks/` (never inside the log directory).
"""

import argparse
from collections import Counter
import datetime
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import sqlite3
import subprocess
import sys
import time

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")

SCRIPT_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPT_DIR))
import logger_setup  # noqa: E402

SESSION_ANCHOR_RE = re.compile(
    r"^<!--\s*session:id=([^|\s]+)\s*\|\s*short=([^|\s]+)\s*\|\s*started=([^-][^>]*?)\s*-->$"
)


def make_short_id(session_id: str) -> str:
    s = (session_id or "").strip()
    if not s:
        return secrets.token_hex(4)
    m = re.match(r"^([0-9a-fA-F]{8})-[0-9a-fA-F]{4}-", s)
    if m:
        return m.group(1).lower()
    alnum = re.sub(r"[^a-zA-Z0-9]", "", s)
    if len(alnum) >= 8:
        return alnum[-8:].lower()
    return hashlib.sha1(s.encode("utf-8")).hexdigest()[:8]


def detect_session_id() -> tuple[str, str]:
    if os.environ.get("HERMES_AGENT", "").lower() == "true":
        val = os.environ.get("HERMES_SESSION_ID", "").strip()
        if val:
            return val, "Hermes"
    if os.environ.get("ANTIGRAVITY_AGENT") == "1":
        val = os.environ.get("ANTIGRAVITY_CONVERSATION_ID", "").strip()
        if val:
            return val, "Antigravity"
    env_order = [
        ("HERMES_SESSION_ID", "Hermes"),
        ("ANTIGRAVITY_CONVERSATION_ID", "Antigravity"),
        ("DSH_SESSION_ID", "DSH（DeepSeek Harness）"),
        ("CODEX_SESSION_ID", "Codex"),
        ("CODEX_THREAD_ID", "Codex"),
        ("CLAUDE_CODE_SESSION_ID", "Claude Code"),
        ("CLAUDE_SESSION_ID", "Claude Code"),
        ("PI_SESSION_ID", "Pi"),
    ]
    for env_key, ai_hint in env_order:
        val = os.environ.get(env_key, "").strip()
        if val:
            return val, ai_hint
    ts = datetime.datetime.now().strftime("%Y%m%d-%H%M")
    return f"manual-{ts}-{secrets.token_hex(3)}", ""


def detect_ai(default_hint: str = "") -> str:
    if os.environ.get("HERMES_AGENT", "").lower() == "true" or os.environ.get("HERMES_SESSION_ID"):
        return "Hermes"
    if os.environ.get("ANTIGRAVITY_AGENT") == "1" or os.environ.get("ANTIGRAVITY_CONVERSATION_ID"):
        return "Antigravity"
    if os.environ.get("DSH_WEB_URL") or os.environ.get("DSH_SESSION_ID"):
        return "DSH（DeepSeek Harness）"
    if os.environ.get("CODEX_SESSION_ID") or os.environ.get("CODEX_THREAD_ID"):
        return "Codex"
    if os.environ.get("CLAUDECODE") == "1" or os.environ.get("CLAUDE_CODE_SESSION_ID"):
        return "Claude Code"
    if os.environ.get("PI_SESSION_ID"):
        return "Pi"
    return default_hint or "未知 AI"


def detect_project() -> tuple[str, str]:
    res = logger_setup.run_git(Path.cwd(), "rev-parse", "--show-toplevel")
    if res.returncode == 0 and res.stdout.strip():
        root = res.stdout.strip().replace("\\", "/")
        return Path(root).name, root
    cwd = Path.cwd().resolve().as_posix()
    return Path(cwd).name, cwd


def _ag_app_data_dir() -> Path:
    env_dir = os.environ.get("ANTIGRAVITY_APP_DATA_DIR", "").strip()
    return Path(env_dir) if env_dir else (Path.home() / ".gemini" / "antigravity")


def _dsh_home() -> Path:
    env_dir = os.environ.get("DSH_HOME", "").strip()
    return Path(env_dir) if env_dir else (Path.home() / ".dsh")


def _dsh_projcache_path(session_id: str) -> Path | None:
    if not session_id:
        return None
    sess_dir = _dsh_home() / "storages" / "session_projcache" / "sessions"
    candidates = [sess_dir / f"{session_id}.json"]
    if not session_id.startswith("session-"):
        candidates.append(sess_dir / f"session-{session_id}.json")
    for p in candidates:
        if p.is_file():
            return p
    return None


def _read_dsh_session_jsonl_text(session_id: str) -> str:
    jsonl_env = os.environ.get("DSH_SESSION_JSONL", "").strip()
    candidates: list[Path] = []
    if jsonl_env:
        candidates.append(Path(jsonl_env))
    if session_id:
        sess_root = _dsh_home() / "sessions"
        if sess_root.exists():
            for d in sess_root.glob(f"*/{session_id}"):
                if d.is_dir():
                    candidates.extend(sorted(d.glob("session*.jsonl*"), reverse=True))
    for path in candidates:
        if not path.is_file():
            continue
        if path.suffix in (".zstd", ".zst"):
            for cmd in (["zstdcat", str(path)], ["zstd", "-dc", str(path)]):
                try:
                    res = subprocess.run(cmd, capture_output=True, check=False)
                    if res.returncode == 0 and res.stdout:
                        return res.stdout.decode("utf-8", errors="ignore")
                except FileNotFoundError:
                    continue
        else:
            return path.read_text(encoding="utf-8", errors="ignore")
    return ""


def detect_native_model(ai: str, session_id: str) -> str:
    home = Path.home()
    try:
        if ai == "Antigravity" and session_id:
            tpath = _ag_app_data_dir() / "brain" / session_id / ".system_generated" / "logs" / "transcript.jsonl"
            if tpath.is_file():
                for line in reversed(tpath.read_text(encoding="utf-8", errors="ignore").splitlines()):
                    if '"model"' in line:
                        obj = json.loads(line)
                        if obj.get("model"):
                            return str(obj["model"]).strip()
        elif ai == "Hermes" and session_id:
            bases = []
            if os.environ.get("HERMES_HOME"):
                bases.append(Path(os.environ["HERMES_HOME"]))
            bases.append(home / ".hermes")
            bases.append(home / "AppData" / "Local" / "hermes")
            for base in bases:
                if not base.exists():
                    continue
                for db in base.rglob("state.db"):
                    con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
                    row = con.execute("SELECT model FROM sessions WHERE id = ?", (session_id,)).fetchone()
                    con.close()
                    if row and row[0]:
                        return str(row[0]).strip()
        elif ai == "Codex" and session_id:
            sess_root = home / ".codex" / "sessions"
            if sess_root.exists():
                for f in sess_root.rglob(f"*{session_id}*.jsonl"):
                    for line in reversed(f.read_text(encoding="utf-8", errors="ignore").splitlines()):
                        if '"turn_context"' in line and '"model"' in line:
                            obj = json.loads(line)
                            m = obj.get("payload", {}).get("model")
                            if m:
                                return str(m).strip()
        elif ai == "DSH（DeepSeek Harness）":
            pc = _dsh_projcache_path(session_id)
            if pc:
                data = json.loads(pc.read_text(encoding="utf-8", errors="ignore"))
                rows = data.get("record", {}).get("rows", {})
                m = (
                    rows.get("modelSelection", {}).get("val", {}).get("lastUsed", {}).get("model")
                    or rows.get("costUsage", {}).get("val", {}).get("last", {}).get("model")
                )
                if m and str(m).strip():
                    return str(m).strip()
            raw = _read_dsh_session_jsonl_text(session_id)
            if raw:
                models = re.findall(r'"model"\s*:\s*"([^"]+)"', raw)
                if models:
                    return Counter(models).most_common(1)[0][0].strip()
        elif ai == "Claude Code" and session_id:
            croot = home / ".claude" / "projects"
            if croot.exists():
                for f in croot.rglob(f"{session_id}.jsonl"):
                    for line in reversed(f.read_text(encoding="utf-8", errors="ignore").splitlines()):
                        if '"assistant"' in line and '"model"' in line:
                            obj = json.loads(line)
                            m = obj.get("message", {}).get("model")
                            if m:
                                return str(m).strip()
    except Exception:
        pass
    return "未知模型"


def detect_native_title(ai: str, session_id: str) -> str:
    """Read native session title from local client database/index if available."""
    home = Path.home()
    try:
        if ai == "Antigravity" and session_id:
            db = _ag_app_data_dir() / "conversation_summaries.db"
            if db.is_file():
                con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
                row = con.execute(
                    "SELECT title FROM conversation_summaries WHERE conversation_id = ?",
                    (session_id,),
                ).fetchone()
                con.close()
                if row and row[0] and str(row[0]).strip():
                    return str(row[0]).strip()
        elif ai == "Hermes" and session_id:
            bases = []
            if os.environ.get("HERMES_HOME"):
                bases.append(Path(os.environ["HERMES_HOME"]))
            bases.append(home / ".hermes")
            bases.append(home / "AppData" / "Local" / "hermes")
            for base in bases:
                if not base.exists():
                    continue
                for db in base.rglob("state.db"):
                    con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
                    row = con.execute("SELECT title FROM sessions WHERE id = ?", (session_id,)).fetchone()
                    con.close()
                    if row and row[0] and str(row[0]).strip():
                        return str(row[0]).strip()
        elif ai == "Codex" and session_id:
            si = home / ".codex" / "session_index.jsonl"
            if si.is_file():
                sid_l = session_id.lower()
                for line in reversed(si.read_text(encoding="utf-8", errors="ignore").splitlines()):
                    if sid_l in line.lower():
                        obj = json.loads(line)
                        if str(obj.get("id", "")).lower() == sid_l and obj.get("thread_name"):
                            return str(obj["thread_name"]).strip()
        elif ai == "DSH（DeepSeek Harness）" and session_id:
            pc = _dsh_projcache_path(session_id)
            if pc:
                data = json.loads(pc.read_text(encoding="utf-8", errors="ignore"))
                t = data.get("record", {}).get("rows", {}).get("title", {}).get("val")
                if t and str(t).strip():
                    return str(t).strip()
        elif ai == "Claude Code" and session_id:
            croot = home / ".claude" / "projects"
            if croot.exists():
                for f in croot.rglob(f"{session_id}.jsonl"):
                    for line in reversed(f.read_text(encoding="utf-8", errors="ignore").splitlines()):
                        if '"customTitle"' in line or '"summary"' in line:
                            obj = json.loads(line)
                            t = obj.get("customTitle") or obj.get("summary")
                            if t and str(t).strip():
                                return str(t).strip()
    except Exception:
        pass
    return ""


def detect_turn_llm_iters(ai: str, session_id: str) -> int | None:
    """Count LLM request iterations in the current user turn from native client logs.

    Since log_turn.py runs during the turn's logging tool call (before the final assistant
    text response), counting assistant/planner responses after the last user message naturally
    offsets the logging iteration (-1) against the pending final reply (+1).
    """
    home = Path.home()
    try:
        if ai == "Antigravity" and session_id:
            tpath = _ag_app_data_dir() / "brain" / session_id / ".system_generated" / "logs" / "transcript.jsonl"
            if tpath.is_file():
                lines = tpath.read_text(encoding="utf-8", errors="ignore").splitlines()
                count = 0
                found_user = False
                for line in reversed(lines):
                    if '"PLANNER_RESPONSE"' in line:
                        try:
                            obj = json.loads(line)
                            if obj.get("type") == "PLANNER_RESPONSE":
                                count += 1
                        except Exception:
                            pass
                    elif '"USER_INPUT"' in line:
                        try:
                            obj = json.loads(line)
                            if obj.get("type") == "USER_INPUT":
                                found_user = True
                                break
                        except Exception:
                            pass
                if found_user and count > 0:
                    return count
        elif ai == "Hermes" and session_id:
            bases = []
            if os.environ.get("HERMES_HOME"):
                bases.append(Path(os.environ["HERMES_HOME"]))
            bases.append(home / ".hermes")
            bases.append(home / "AppData" / "Local" / "hermes")
            for base in bases:
                if not base.exists():
                    continue
                for db in base.rglob("state.db"):
                    con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
                    try:
                        row = con.execute(
                            "SELECT MAX(id) FROM messages WHERE session_id = ? AND role = 'user'",
                            (session_id,),
                        ).fetchone()
                        if row and row[0] is not None:
                            cnt_row = con.execute(
                                "SELECT COUNT(*) FROM messages WHERE session_id = ? AND role = 'assistant' AND id > ?",
                                (session_id, row[0]),
                            ).fetchone()
                            if cnt_row and int(cnt_row[0] or 0) > 0:
                                return int(cnt_row[0])
                    finally:
                        con.close()
        elif ai == "Claude Code" and session_id:
            croot = home / ".claude" / "projects"
            if croot.exists():
                for f in croot.rglob(f"{session_id}.jsonl"):
                    lines = f.read_text(encoding="utf-8", errors="ignore").splitlines()
                    asst_ids: set[str] = set()
                    asst_anon = 0
                    found_user = False
                    for line in reversed(lines):
                        if '"assistant"' not in line and '"user"' not in line:
                            continue
                        try:
                            obj = json.loads(line)
                        except Exception:
                            continue
                        t = obj.get("type")
                        if t == "assistant":
                            mid = (obj.get("message") or {}).get("id")
                            if mid:
                                asst_ids.add(str(mid))
                            else:
                                asst_anon += 1
                        elif t == "user":
                            content = (obj.get("message") or {}).get("content")
                            is_tool_res = isinstance(content, list) and all(
                                isinstance(x, dict) and x.get("type") == "tool_result" for x in content
                            )
                            if not is_tool_res:
                                found_user = True
                                break
                    total = len(asst_ids) + asst_anon
                    if found_user and total > 0:
                        return total
        elif ai == "Codex" and session_id:
            sess_root = home / ".codex" / "sessions"
            if sess_root.exists():
                for f in sess_root.rglob(f"*{session_id}*.jsonl"):
                    lines = f.read_text(encoding="utf-8", errors="ignore").splitlines()
                    count = 0
                    found_user = False
                    for line in reversed(lines):
                        try:
                            obj = json.loads(line)
                        except Exception:
                            continue
                        t = obj.get("type")
                        p = obj.get("payload") or {}
                        if t == "response_item" and p.get("role") == "assistant":
                            count += 1
                        elif (t == "event_msg" and p.get("type") == "user_message") or (
                            t == "response_item" and p.get("role") == "user"
                        ):
                            found_user = True
                            break
                    if found_user and count > 0:
                        return count
        elif ai == "DSH（DeepSeek Harness）" and session_id:
            raw = _read_dsh_session_jsonl_text(session_id)
            if raw:
                count = 0
                found_user = False
                for line in reversed(raw.splitlines()):
                    if '"assistant"' not in line and '"user"' not in line:
                        continue
                    try:
                        obj = json.loads(line)
                    except Exception:
                        continue
                    role = obj.get("role") or (obj.get("message") or {}).get("role")
                    if role == "assistant":
                        count += 1
                    elif role == "user":
                        found_user = True
                        break
                if found_user and count > 0:
                    return count
    except Exception:
        pass
    return None


def extract_antigravity_quotes(session_id: str) -> list[str]:
    """Extract ordered `@[Quote] is a [Text Block]:` contents from the most recent USER_INPUT containing quotes."""
    if not session_id:
        return []
    tpath = _ag_app_data_dir() / "brain" / session_id / ".system_generated" / "logs" / "transcript.jsonl"
    if not tpath.is_file():
        return []
    try:
        pattern = re.compile(
            r"@\[Quote\] is a \[Text Block\]:\r?\n(.*?)(?=\r?\n@\[|\r?\nThe user has uploaded|\Z)",
            re.DOTALL,
        )
        for line in reversed(tpath.read_text(encoding="utf-8", errors="ignore").splitlines()):
            if '"USER_INPUT"' not in line or "@[Quote] is a [Text Block]:" not in line:
                continue
            obj = json.loads(line)
            if obj.get("type") != "USER_INPUT":
                continue
            content = str(obj.get("content", ""))
            m_meta = re.search(r"<ADDITIONAL_METADATA>(.*?)</ADDITIONAL_METADATA>", content, re.DOTALL)
            if not m_meta:
                continue
            found = [m.group(1).strip() for m in pattern.finditer(m_meta.group(1))]
            if found:
                return found
    except Exception:
        pass
    return []


def expand_quotes(user_text: str, quotes: list[str]) -> str:
    """Expand `@[Quote]` placeholders using provided or auto-extracted quote blocks."""
    if "@[Quote]" not in user_text or not quotes:
        return user_text
    idx = 0
    long_blocks = []

    def _repl(_m):
        nonlocal idx
        if idx >= len(quotes):
            return "@[Quote]"
        q = quotes[idx].strip()
        idx += 1
        if "\n" not in q and len(q) <= 80:
            return f"「引用：{q}」"
        ref_no = len(long_blocks) + 1
        long_blocks.append((ref_no, q))
        return f"[引用 {ref_no}]"

    expanded = re.sub(r"@\[Quote\]", _repl, user_text)
    if long_blocks:
        suffix = ["", ""]
        for ref_no, q in long_blocks:
            suffix.append(f"[引用 {ref_no}]：")
            for ql in q.splitlines():
                suffix.append(f"> {ql}" if ql else ">")
        expanded = expanded.rstrip() + "\n" + "\n".join(suffix).lstrip("\n")
    return expanded


def make_turn_preview(user_text: str, max_chars: int = 20) -> str:
    flat = re.sub(r"\s+", " ", (user_text or "")).strip()
    if not flat:
        return "（无文本）"
    if len(flat) <= max_chars:
        return flat
    return flat[:max_chars] + "…"


def fallback_title(user_text: str, project: str, short_id: str) -> str:
    for line in (user_text or "").splitlines():
        s = re.sub(r"\[图片\]|\[附件：[^\]]*\]|@\[Quote\]", "", line).strip()
        if s:
            return s[:24] + ("…" if len(s) > 24 else "")
    return f"{project} 会话（{short_id}）" if project else f"会话（{short_id}）"


class FileLock:
    def __init__(self, path: Path, retries: int = 8, delay: float = 0.25):
        self.path = path
        self.retries = retries
        self.delay = delay
        self.fd = None

    def __enter__(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        for i in range(self.retries):
            fd = None
            try:
                fd = os.open(str(self.path), os.O_CREAT | os.O_RDWR)
                if os.name == "nt":
                    import msvcrt
                    msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                self.fd = fd
                return self
            except OSError:
                if fd is not None:
                    try:
                        os.close(fd)
                    except OSError:
                        pass
                if i == self.retries - 1:
                    raise
                time.sleep(self.delay)

    def __exit__(self, exc_type, exc, tb):
        if self.fd is not None:
            try:
                if os.name == "nt":
                    import msvcrt
                    msvcrt.locking(self.fd, msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(self.fd, fcntl.LOCK_UN)
            except OSError:
                pass
            try:
                os.close(self.fd)
            except OSError:
                pass
            self.fd = None


def atomic_write_text(path: Path, text: str) -> None:
    """Encode then write to a temp file and atomically replace; keeps original intact on failure."""
    data = text.encode("utf-8")
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        tmp.write_bytes(data)
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            tmp.unlink()


def local_lock_path(log_root: Path, key: str) -> Path:
    root_hash = hashlib.sha1(str(log_root.resolve()).lower().encode("utf-8")).hexdigest()[:10]
    return Path.home() / ".agent-logger" / "locks" / f"{root_hash}_{key}.lock"


def format_user_quote(user_text: str) -> str:
    lines = (user_text or "").splitlines()
    if not lines:
        return "  >"
    return "\n".join("  >" if l == "" else f"  > {l}" for l in lines)


def parse_day_doc(text: str, date_str: str) -> dict:
    """Parse a single-day session-grouped Markdown file into structured parts."""
    body = text
    if text.startswith("---\n") or text.startswith("---\r\n"):
        lines = text.splitlines()
        for i in range(1, len(lines)):
            if lines[i].strip() == "---":
                body = "\n".join(lines[i + 1:]).lstrip("\r\n")
                break

    anchor_pat = re.compile(r"(?m)^(?:---\s*\r?\n\s*\r?\n)?(?=<!--\s*session:id=)")
    parts = anchor_pat.split(body)
    header_part = parts[0].rstrip() if parts else f"# {date_str} 每日记录"
    if not header_part.strip():
        header_part = f"# {date_str} 每日记录"

    sessions = []
    for raw_sec in parts[1:]:
        sec = raw_sec.strip()
        if not sec:
            continue
        sec_lines = sec.splitlines()
        m_a = SESSION_ANCHOR_RE.match(sec_lines[0].strip())
        if not m_a:
            continue
        sid, short_id, started = m_a.group(1), m_a.group(2), m_a.group(3).strip()
        heading = ""
        meta_lines = []
        turn_start_idx = len(sec_lines)
        for idx in range(1, len(sec_lines)):
            ln = sec_lines[idx]
            if ln.startswith("## ") and not heading:
                heading = ln[3:].strip()
            elif re.match(r"^### (?:回合 )?\d+\s*\|", ln):
                turn_start_idx = idx
                break
            elif heading and ln.startswith("> "):
                meta_lines.append(ln)
        rest_lines = sec_lines[turn_start_idx:]
        next_links = []
        turn_lines = []
        for ln in rest_lines:
            if ln.startswith("> **后续续聊**："):
                next_links.append(ln)
            else:
                turn_lines.append(ln)
        proj, ai, model, src_path = "", "", "", ""
        for ml in meta_lines:
            mp = re.search(r"\*\*项目\*\*：`([^`]+)`", ml)
            if mp:
                proj = mp.group(1)
            me = re.search(r"\*\*环境\*\*：([^/|]+?)\s*/\s*([^|]+)", ml)
            if me:
                ai, model = me.group(1).strip(), me.group(2).strip()
            ms = re.search(r"\*\*来源\*\*：`([^`]+)`", ml)
            if ms:
                src_path = ms.group(1).strip()

        sessions.append({
            "session_id": sid,
            "short_id": short_id,
            "started": started,
            "heading": heading,
            "meta_lines": meta_lines,
            "turn_body": "\n".join(turn_lines).strip(),
            "next_links": next_links,
            "project": proj,
            "ai": ai,
            "model": model,
            "source_path": src_path,
        })

    return {"header": header_part, "sessions": sessions}


def is_summary_done(header: str) -> bool:
    if not header:
        return False
    lines = header.splitlines()
    h1 = lines[0] if lines else ""
    if "每日总结" not in h1:
        return False
    m = re.search(r"(?m)^##\s+当日总结\s*$", header)
    if not m:
        return False
    after = header[m.end():].strip()
    if not after or "跨日后自动生成" in after:
        return False
    return True


def render_day_doc(doc: dict, date_str: str) -> str:
    sessions = doc["sessions"]
    sessions.sort(key=lambda s: (s["started"], s["short_id"]))

    total_turns = 0
    latest_hhmm = "00:00"
    for s in sessions:
        t_times = re.findall(r"^### (?:回合 )?\d+\s*\|\s*(\d{2}:\d{2})", s["turn_body"], flags=re.M)
        total_turns += len(t_times)
        if t_times and t_times[-1] > latest_hhmm:
            latest_hhmm = t_times[-1]

    projects = [p for p, _ in Counter(s["project"] for s in sessions if s["project"]).most_common()]
    ais = [a for a, _ in Counter(s["ai"] for s in sessions if s["ai"]).most_common()]
    summary_done = is_summary_done(doc["header"])

    fm = [
        "---",
        f"date: {date_str}",
        f"sessions: {len(sessions)}",
        f"turns: {total_turns}",
        f"summary_done: {'true' if summary_done else 'false'}",
    ]
    if projects:
        fm.append("projects:")
        fm.extend(f"  - {p}" for p in projects)
    if ais:
        fm.append("ai_clients:")
        fm.extend(f"  - {a}" for a in ais)
    fm.append(f"updated_at: {date_str} {latest_hhmm}:00")
    fm.append("---")
    fm.append("")

    out = fm + [doc["header"].rstrip(), ""]
    for s in sessions:
        out.append("---")
        out.append("")
        out.append(f"<!-- session:id={s['session_id']} | short={s['short_id']} | started={s['started']} -->")
        out.append(f"## {s['heading']}")
        for ml in s["meta_lines"]:
            out.append(ml)
        out.append("")
        if s["turn_body"]:
            out.append(s["turn_body"].rstrip())
            out.append("")
        for nl in s["next_links"]:
            out.append(nl)
        if s["next_links"]:
            out.append("")

    return "\n".join(out).rstrip() + "\n"


def find_previous_day_session(log_root: Path, session_id: str, today_str: str, lookback_days: int = 14):
    today = datetime.date.fromisoformat(today_str)
    for delta in range(1, lookback_days + 1):
        d = (today - datetime.timedelta(days=delta)).isoformat()
        fpath = log_root / d[:4] / d[5:7] / f"{d}.md"
        if not fpath.is_file():
            continue
        txt = fpath.read_text(encoding="utf-8-sig", errors="ignore")
        if f"session:id={session_id} " in txt:
            doc = parse_day_doc(txt, d)
            for s in doc["sessions"]:
                if s["session_id"] == session_id:
                    return d, fpath, s["heading"]
    return None, None, None


def append_next_link_to_prev_day(log_root: Path, prev_date: str, prev_path: Path, session_id: str, today_str: str, today_heading: str):
    link_line = f"> **后续续聊**：[[{today_str}#{today_heading}]]"
    with FileLock(local_lock_path(log_root, f"day_{prev_date}")):
        txt = prev_path.read_text(encoding="utf-8-sig")
        doc = parse_day_doc(txt, prev_date)
        changed = False
        for s in doc["sessions"]:
            if s["session_id"] == session_id:
                if link_line not in s["next_links"]:
                    s["next_links"].append(link_line)
                    changed = True
                break
        if changed:
            atomic_write_text(prev_path, render_day_doc(doc, prev_date))


def _build_session_meta_bar(project: str, start_hhmm: str, end_hhmm: str, count: int, ai: str, model: str, short_id: str) -> str:
    parts = []
    if project:
        parts.append(f"**项目**：`{project}`")
    parts.append(f"**时间**：{start_hhmm}–{end_hhmm}（{count} 回合）")
    if ai and model:
        parts.append(f"**环境**：{ai} / {model}")
    elif ai:
        parts.append(f"**环境**：{ai}")
    elif model:
        parts.append(f"**环境**：{model}")
    parts.append(f"**ID**：`{short_id}`")
    return "> " + " | ".join(parts)


def find_pending_summaries(log_root: Path, today_str: str, lookback_days: int = 14) -> tuple[list[dict], list[str]]:
    """Optional scan of recent past days (< today_str) and prior month for missing summaries."""
    pending_daily: list[dict] = []
    today = datetime.date.fromisoformat(today_str)
    for delta in range(1, lookback_days + 1):
        d_obj = today - datetime.timedelta(days=delta)
        d_str = d_obj.isoformat()
        fpath = log_root / d_str[:4] / d_str[5:7] / f"{d_str}.md"
        if not fpath.is_file():
            continue
        try:
            raw = fpath.read_text(encoding="utf-8-sig", errors="ignore")
            doc = parse_day_doc(raw[:8192], d_str)
            if not is_summary_done(doc["header"]):
                pending_daily.append({"date": d_str, "file": fpath.resolve().as_posix()})
        except Exception:
            continue

    pending_monthly: list[str] = []
    first_of_month = today.replace(day=1)
    prev_month_end = first_of_month - datetime.timedelta(days=1)
    ym = prev_month_end.strftime("%Y-%m")
    m_dir = log_root / ym[:4] / ym[5:7]
    if m_dir.is_dir():
        has_day = any(re.match(r"^\d{4}-\d{2}-\d{2}\.md$", p.name) for p in m_dir.iterdir() if p.is_file())
        m_sum = m_dir / f"_{ym} 月度总结.md"
        if has_day and not m_sum.is_file():
            pending_monthly.append(ym)

    return pending_daily, pending_monthly


def log_turn(payload: dict, log_root: Path | None = None, excluded_fields: list[str] | None = None, check_summaries: bool = False) -> dict:
    t0 = time.perf_counter()
    if log_root is None:
        resolved = logger_setup.resolve()
        log_root = Path(resolved["log_root"])
        default_device = resolved["host"]
        excluded = set(resolved.get("excluded_fields", []))
    else:
        default_device = logger_setup.hostname()
        excluded = set(excluded_fields or [])

    if excluded_fields is not None:
        excluded = set(excluded_fields)

    raw_sid = (payload.get("session_id") or "").strip()
    if raw_sid:
        session_id, ai_hint = raw_sid, ""
    else:
        session_id, ai_hint = detect_session_id()
    short_id = make_short_id(session_id)

    now = datetime.datetime.now()
    ts_str = (payload.get("timestamp") or now.strftime("%Y-%m-%d %H:%M:%S")).strip()
    date_str = ts_str[:10]
    hhmm = ts_str[11:16] if len(ts_str) >= 16 else now.strftime("%H:%M")

    device = "" if "device" in excluded else (payload.get("device") or default_device).strip()
    if "project" in excluded and "source" in excluded:
        project, source_path = "", ""
    elif payload.get("project") and payload.get("source_path"):
        project = "" if "project" in excluded else payload["project"].strip()
        source_path = "" if "source" in excluded else payload["source_path"].strip()
    else:
        det_proj, det_src = detect_project()
        project = "" if "project" in excluded else (payload.get("project") or det_proj).strip()
        source_path = "" if "source" in excluded else (payload.get("source_path") or det_src).strip()

    ai_detected = (payload.get("ai") or detect_ai(ai_hint)).strip()
    ai = "" if "ai" in excluded else ai_detected
    if "model" in excluded:
        model = ""
    else:
        model = (payload.get("model") or "").strip()
        if not model or model == "未知模型":
            model = detect_native_model(ai_detected, session_id)

    user_raw = payload.get("user")
    reply_text = (payload.get("reply") or "").strip()
    if "user" not in excluded and user_raw is None:
        raise ValueError("缺少 user 字段")
    if "reply" not in excluded and not reply_text:
        raise ValueError("缺少 reply 字段")

    quotes = payload.get("quotes")
    if "user" in excluded:
        user_text = ""
        quotes = []
    else:
        if quotes is None and "@[Quote]" in (user_raw or "") and ai_detected == "Antigravity":
            quotes = extract_antigravity_quotes(session_id)
        user_text = expand_quotes(user_raw or "", quotes or [])

    native_title = detect_native_title(ai_detected, session_id)
    session_title = (native_title or payload.get("session_title") or "").strip()
    is_native_title = bool(native_title)

    image_notes = "" if "image_description" in excluded else (payload.get("image_notes") or "").strip()
    files = [] if "files" in excluded else (payload.get("files") or [])
    if "skills" in excluded:
        skills = []
    else:
        skills = payload.get("skills") or []
        if isinstance(skills, str):
            skills = [s.strip() for s in re.split(r"[、,，]", skills) if s.strip()]

    raw_tc = payload.get("tool_calls")
    tool_calls_est = False
    if raw_tc is not None and str(raw_tc).strip() != "":
        try:
            tool_calls = max(0, int(raw_tc))
        except (TypeError, ValueError):
            non_logger = [s for s in skills if s.lower() not in ("conversation-topic-logger", "agent-logger")]
            tool_calls = 1 + len(files) + len(non_logger)
            tool_calls_est = True
    else:
        non_logger = [s for s in skills if s.lower() not in ("conversation-topic-logger", "agent-logger")]
        tool_calls = 1 + len(files) + len(non_logger)
        tool_calls_est = True
    tool_calls_str = f"~{tool_calls}" if tool_calls_est else str(tool_calls)

    # Detect LLM iteration count (prefer native transcript/DB, then explicit payload, then estimate)
    llm_iters_est = False
    native_iters = detect_turn_llm_iters(ai_detected, session_id)
    raw_iters = payload.get("llm_iters")
    if native_iters is not None and native_iters > 0:
        llm_iters = native_iters
    elif raw_iters is not None and str(raw_iters).strip() != "":
        try:
            llm_iters = max(1, int(raw_iters))
        except (TypeError, ValueError):
            llm_iters = 1 if tool_calls == 0 else max(2, (tool_calls + 1) // 2 + 1)
            llm_iters_est = True
    else:
        llm_iters = 1 if tool_calls == 0 else max(2, (tool_calls + 1) // 2 + 1)
        llm_iters_est = True
    llm_iters_str = f"~{llm_iters}" if llm_iters_est else str(llm_iters)

    day_dir = log_root / date_str[:4] / date_str[5:7]
    day_dir.mkdir(parents=True, exist_ok=True)
    day_path = day_dir / f"{date_str}.md"

    prev_info = None
    with FileLock(local_lock_path(log_root, f"day_{date_str}")):
        if day_path.is_file():
            doc = parse_day_doc(day_path.read_text(encoding="utf-8-sig"), date_str)
        else:
            doc = parse_day_doc("", date_str)

        all_day_turns = [
            int(m)
            for s in doc["sessions"]
            for m in re.findall(r"^### (?:回合 )?(\d+)\s*\|", s["turn_body"], flags=re.M)
        ]
        all_day_turns.extend(int(m) for m in re.findall(r"^### (?:回合 )?(\d+)\s*\|", doc["header"], flags=re.M))
        next_turn = (max(all_day_turns) + 1) if all_day_turns else 1

        target = next((s for s in doc["sessions"] if s["session_id"] == session_id), None)
        if target is None:
            prev_date, prev_path, prev_heading = find_previous_day_session(log_root, session_id, date_str)
            base_title = session_title or fallback_title(user_text, project, short_id)
            if prev_date:
                heading = f"{base_title}（续 {prev_date[5:]}）"
                prev_info = (prev_date, prev_path, heading)
            else:
                heading = base_title

            meta_lines = [
                _build_session_meta_bar(project, hhmm, hhmm, 1, ai, model, short_id),
            ]
            if source_path:
                meta_lines.append(f"> **来源**：`{source_path}`")
            if prev_date and prev_heading:
                meta_lines.append(f"> **续接前文**：[[{prev_date}#{prev_heading}]]")

            target = {
                "session_id": session_id,
                "short_id": short_id,
                "started": f"{date_str} {hhmm}",
                "heading": heading,
                "meta_lines": meta_lines,
                "turn_body": "",
                "next_links": [],
                "project": project,
                "ai": ai,
                "model": model,
                "source_path": source_path,
            }
            doc["sessions"].append(target)
        else:
            sess_turn_count = len(re.findall(r"^### (?:回合 )?\d+\s*\|", target["turn_body"], flags=re.M)) + 1
            if is_native_title:
                m_cont = re.search(r"（续 \d{2}-\d{2}）$", target["heading"])
                cont_suffix = m_cont.group(0) if m_cont else ""
                target["heading"] = f"{native_title}{cont_suffix}"
            start_hhmm = target["started"].split()[-1] if " " in target["started"] else hhmm
            if model and model != "未知模型":
                target["model"] = model
            if target["meta_lines"]:
                target["meta_lines"][0] = _build_session_meta_bar(
                    target["project"] or project,
                    start_hhmm,
                    hhmm,
                    sess_turn_count,
                    target["ai"] or ai,
                    target["model"] or model,
                    short_id,
                )

        preview_20 = "（已排除用户原文）" if "user" in excluded else make_turn_preview(user_text, 20)
        t_lines = [f"### {next_turn} | {hhmm} | {preview_20}"]
        if "user" not in excluded:
            t_lines.append("- **用户**：")
            t_lines.append(format_user_quote(user_text))
        if image_notes:
            t_lines.append(f"- **图片说明**：{image_notes}")
        if "reply" not in excluded and reply_text:
            t_lines.append(f"- **回复**：{reply_text}")
        if files:
            t_lines.append("- **文件**：")
            for fitem in files:
                t_lines.append(f"  - {fitem}")
        if skills:
            t_lines.append(f"- **Skill**：{'、'.join(skills)}")
        env_parts = []
        if ai:
            env_parts.append(f"AI={ai}")
        if model:
            env_parts.append(f"模型={model}")
        if device:
            env_parts.append(f"设备={device}")
        if project:
            env_parts.append(f"项目={project}")
        env_parts.append(f"工具={tool_calls_str}")
        env_parts.append(f"迭代={llm_iters_str}")
        t_lines.append("- **环境**：" + " | ".join(env_parts))
        turn_block = "\n".join(t_lines)

        target["turn_body"] = (target["turn_body"].rstrip() + "\n\n" + turn_block).strip()

        rendered = render_day_doc(doc, date_str)
        atomic_write_text(day_path, rendered)

        verify = day_path.read_text(encoding="utf-8")
        if f"session:id={session_id} " not in verify or f"### {next_turn} | {hhmm}" not in verify:
            raise RuntimeError("回读校验失败")

    if prev_info:
        prev_date, prev_path, today_heading = prev_info
        append_next_link_to_prev_day(log_root, prev_date, prev_path, session_id, date_str, today_heading)

    elapsed_ms = round((time.perf_counter() - t0) * 1000, 1)
    result = {
        "ok": True,
        "date": date_str,
        "session_id": session_id,
        "short_id": short_id,
        "session_title": target["heading"],
        "turn_no": next_turn,
        "tool_calls": tool_calls,
        "tool_calls_estimated": tool_calls_est,
        "llm_iters": llm_iters,
        "llm_iters_estimated": llm_iters_est,
        "quotes_expanded": len(quotes or []),
        "elapsed_ms": elapsed_ms,
        "day_file": day_path.resolve().as_posix(),
    }
    if check_summaries:
        pending_daily, pending_monthly = find_pending_summaries(log_root, date_str)
        if pending_daily:
            result["pending_daily_summaries"] = pending_daily
        if pending_monthly:
            result["pending_monthly_summaries"] = pending_monthly
    return result


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--root", help="可选：显式指定日志根目录")
    p.add_argument("--json-file", help="从 JSON 文件读取，省略则读 stdin")
    p.add_argument("--check-summaries", action="store_true", help="可选：顺带检查近 14 天与上月是否有未完成的每日/月度总结")
    args = p.parse_args()
    root = Path(args.root).resolve() if args.root else None
    try:
        raw = Path(args.json_file).read_text(encoding="utf-8") if args.json_file else sys.stdin.buffer.read().decode("utf-8-sig")
        payload = json.loads(raw)
        result = log_turn(payload, log_root=root, check_summaries=args.check_summaries)
    except Exception as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False))
        return 1
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
