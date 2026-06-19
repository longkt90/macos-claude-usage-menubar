"""Data layer: incrementally parse Claude Code session transcripts and aggregate usage.

Claude Code writes one JSONL file per session under ~/.claude/projects/<project>/<session>.jsonl.
Each assistant message carries a `usage` block (input/output/cache tokens) and a `model`.
Prompts are tracked via user messages that carry a `promptId`; assistant turns are attributed
to the prompt that is currently "open". Tool calls appear as `tool_use` content blocks, and
the size of each tool's result (fed back into context) is the signal for "which tool cost the
most tokens".

The parser is incremental: JSONL files are append-only, so we remember the byte offset already
consumed per file and only read what's new on each refresh.
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from pathlib import Path

PROJECTS_DIR = Path.home() / ".claude" / "projects"

# Per-million-token pricing. Cache reads bill at ~0.10x input; 5m cache writes at 1.25x,
# 1h cache writes at 2.0x. Verify against current pricing at platform.claude.com/docs/pricing.
PRICING = {
    "claude-fable-5":   {"in": 10.0, "out": 50.0},
    "claude-mythos-5":  {"in": 10.0, "out": 50.0},
    "claude-opus-4-8":  {"in": 5.0,  "out": 25.0},
    "claude-opus-4-7":  {"in": 5.0,  "out": 25.0},
    "claude-opus-4-6":  {"in": 5.0,  "out": 25.0},
    "claude-opus-4-5":  {"in": 5.0,  "out": 25.0},
    "claude-sonnet-4-6": {"in": 3.0, "out": 15.0},
    "claude-sonnet-4-5": {"in": 3.0, "out": 15.0},
    "claude-haiku-4-5": {"in": 1.0,  "out": 5.0},
}
DEFAULT_PRICING = {"in": 5.0, "out": 25.0}
CACHE_READ_MULT = 0.10
CACHE_WRITE_5M_MULT = 1.25
CACHE_WRITE_1H_MULT = 2.0


def _price(model: str, usage: dict) -> float:
    """Dollar cost of one assistant message's usage block."""
    rates = PRICING.get(model, DEFAULT_PRICING)
    in_rate = rates["in"] / 1_000_000
    out_rate = rates["out"] / 1_000_000

    inp = usage.get("input_tokens", 0)
    out = usage.get("output_tokens", 0)
    cache_read = usage.get("cache_read_input_tokens", 0)

    # Prefer the precise 5m/1h split when present.
    cc = usage.get("cache_creation") or {}
    write_5m = cc.get("ephemeral_5m_input_tokens")
    write_1h = cc.get("ephemeral_1h_input_tokens")
    if write_5m is None and write_1h is None:
        write_5m = usage.get("cache_creation_input_tokens", 0)
        write_1h = 0

    cost = inp * in_rate + out * out_rate
    cost += cache_read * in_rate * CACHE_READ_MULT
    cost += (write_5m or 0) * in_rate * CACHE_WRITE_5M_MULT
    cost += (write_1h or 0) * in_rate * CACHE_WRITE_1H_MULT
    return cost


def _total_tokens(usage: dict) -> int:
    """Every token the model actually processed for this message."""
    return (
        usage.get("input_tokens", 0)
        + usage.get("output_tokens", 0)
        + usage.get("cache_read_input_tokens", 0)
        + usage.get("cache_creation_input_tokens", 0)
    )


@dataclass
class Bucket:
    """A named slice of usage — one prompt, one tool, or one skill."""
    label: str
    tokens: int = 0          # billed tokens attributed to this bucket
    output_tokens: int = 0
    result_tokens: int = 0   # estimated tokens this thing dumped back into context
    calls: int = 0
    cost: float = 0.0


@dataclass
class Session:
    session_id: str
    project: str
    cwd: str = ""
    git_branch: str = ""
    first_ts: str = ""
    last_ts: str = ""
    last_mtime: float = 0.0
    tokens: int = 0
    output_tokens: int = 0
    cost: float = 0.0
    by_prompt: dict = field(default_factory=dict)  # promptId -> Bucket
    by_tool: dict = field(default_factory=dict)     # tool name -> Bucket
    by_skill: dict = field(default_factory=dict)    # skill name -> Bucket
    # Parser state, persisted across refreshes:
    _current_prompt: str | None = None
    _tool_names: dict = field(default_factory=dict)  # tool_use id -> tool name

    def short_id(self) -> str:
        return self.session_id[:8]

    def title(self) -> str:
        first = next(iter(self.by_prompt.values()), None)
        if first and first.label:
            return first.label
        return self.short_id()


class UsageTracker:
    def __init__(self, max_age_days: int = 14):
        self.max_age_days = max_age_days
        self.sessions: dict[str, Session] = {}
        self._offsets: dict[str, int] = {}  # file path -> bytes consumed

    # ---- public API -------------------------------------------------------

    def refresh(self) -> None:
        if not PROJECTS_DIR.exists():
            return
        cutoff = time.time() - self.max_age_days * 86400
        for path in PROJECTS_DIR.glob("*/*.jsonl"):
            try:
                st = path.stat()
            except OSError:
                continue
            if st.st_mtime < cutoff:
                continue
            self._consume(path, st.st_mtime)

    def today_totals(self) -> tuple[int, float, int]:
        """(tokens, cost, session_count) for sessions active today."""
        today = time.strftime("%Y-%m-%d")
        tokens = cost = count = 0
        for s in self.sessions.values():
            if s.last_ts[:10] == today:
                tokens += s.tokens
                cost += s.cost
                count += 1
        return tokens, cost, count

    def recent_sessions(self, limit: int = 10) -> list[Session]:
        return sorted(
            self.sessions.values(), key=lambda s: s.last_mtime, reverse=True
        )[:limit]

    def active_session(self) -> Session | None:
        recent = self.recent_sessions(1)
        return recent[0] if recent else None

    def top_prompts(self, limit: int = 5) -> list[tuple[Session, Bucket]]:
        items = [
            (s, b) for s in self.sessions.values() for b in s.by_prompt.values()
        ]
        items.sort(key=lambda sb: sb[1].tokens, reverse=True)
        return items[:limit]

    def top_tools(self, limit: int = 8) -> list[Bucket]:
        merged: dict[str, Bucket] = {}
        for s in self.sessions.values():
            for name, b in s.by_tool.items():
                m = merged.setdefault(name, Bucket(name))
                m.calls += b.calls
                m.result_tokens += b.result_tokens
        return sorted(merged.values(), key=lambda b: b.result_tokens, reverse=True)[:limit]

    def top_skills(self, limit: int = 8) -> list[Bucket]:
        merged: dict[str, Bucket] = {}
        for s in self.sessions.values():
            for name, b in s.by_skill.items():
                m = merged.setdefault(name, Bucket(name))
                m.calls += b.calls
        return sorted(merged.values(), key=lambda b: b.calls, reverse=True)[:limit]

    # ---- parsing ----------------------------------------------------------

    def _consume(self, path: Path, mtime: float) -> None:
        key = str(path)
        offset = self._offsets.get(key, 0)
        try:
            size = path.stat().st_size
        except OSError:
            return
        if size < offset:  # file rotated/truncated — reparse from scratch
            offset = 0
        if size == offset:
            return

        with open(path, "rb") as fh:
            fh.seek(offset)
            data = fh.read()
        # Only consume up to the last complete line (file may be mid-write).
        last_nl = data.rfind(b"\n")
        if last_nl == -1:
            return
        consumed = data[: last_nl + 1]
        self._offsets[key] = offset + last_nl + 1

        project = path.parent.name
        for raw in consumed.split(b"\n"):
            if not raw.strip():
                continue
            try:
                obj = json.loads(raw)
            except json.JSONDecodeError:
                continue
            self._handle(obj, project, mtime)

    def _session_for(self, sid: str, project: str, mtime: float) -> Session:
        s = self.sessions.get(sid)
        if s is None:
            s = Session(session_id=sid, project=project)
            self.sessions[sid] = s
        s.last_mtime = max(s.last_mtime, mtime)
        return s

    def _handle(self, obj: dict, project: str, mtime: float) -> None:
        t = obj.get("type")
        sid = obj.get("sessionId")
        if not sid:
            return
        s = self._session_for(sid, project, mtime)

        ts = obj.get("timestamp")
        if ts:
            if not s.first_ts:
                s.first_ts = ts
            s.last_ts = ts
        if obj.get("cwd"):
            s.cwd = obj["cwd"]
        if obj.get("gitBranch"):
            s.git_branch = obj["gitBranch"]

        if t == "user":
            self._handle_user(obj, s)
        elif t == "assistant":
            self._handle_assistant(obj, s)

    def _handle_user(self, obj: dict, s: Session) -> None:
        # A real user prompt opens a new prompt bucket. Tool-result messages
        # (which carry toolUseResult) must NOT reset the current prompt.
        tool_result = obj.get("toolUseResult")
        if tool_result is not None:
            self._attribute_tool_result(obj, s, tool_result)
            return

        prompt_id = obj.get("promptId")
        if prompt_id:
            s._current_prompt = prompt_id
            bucket = s.by_prompt.get(prompt_id)
            if bucket is None:
                text = self._extract_text(obj.get("message", {}).get("content"))
                bucket = Bucket(label=(text[:60] if text else prompt_id[:8]))
                s.by_prompt[prompt_id] = bucket

    def _handle_assistant(self, obj: dict, s: Session) -> None:
        msg = obj.get("message", {})
        usage = msg.get("usage") or {}
        model = msg.get("model", "")

        tokens = _total_tokens(usage)
        out = usage.get("output_tokens", 0)
        cost = _price(model, usage)

        s.tokens += tokens
        s.output_tokens += out
        s.cost += cost

        if s._current_prompt and s._current_prompt in s.by_prompt:
            pb = s.by_prompt[s._current_prompt]
            pb.tokens += tokens
            pb.output_tokens += out
            pb.cost += cost

        for block in msg.get("content", []):
            if not isinstance(block, dict) or block.get("type") != "tool_use":
                continue
            name = block.get("name", "?")
            tb = s.by_tool.setdefault(name, Bucket(name))
            tb.calls += 1
            # Map this tool_use id to its name so we can size its result later.
            tid = block.get("id")
            if tid:
                s._tool_names[tid] = name
            if name == "Skill":
                skill = (block.get("input") or {}).get("skill", "?")
                sb = s.by_skill.setdefault(skill, Bucket(skill))
                sb.calls += 1

    def _attribute_tool_result(self, obj: dict, s: Session, result) -> None:
        # Estimate the tokens this tool result fed back into context (~4 chars/token).
        try:
            size = len(json.dumps(result, default=str))
        except (TypeError, ValueError):
            size = len(str(result))
        est_tokens = size // 4

        name = None
        for block in obj.get("message", {}).get("content", []):
            if isinstance(block, dict) and block.get("type") == "tool_result":
                tid = block.get("tool_use_id")
                if tid and tid in s._tool_names:
                    name = s._tool_names[tid]
                    break
        if name is None:
            return
        tb = s.by_tool.setdefault(name, Bucket(name))
        tb.result_tokens += est_tokens

    @staticmethod
    def _extract_text(content) -> str:
        if isinstance(content, str):
            return content.strip()
        if isinstance(content, list):
            for block in content:
                if isinstance(block, dict) and block.get("type") == "text":
                    return (block.get("text") or "").strip()
        return ""


def humanize(n: int) -> str:
    if n >= 1_000_000:
        return f"{n / 1_000_000:.1f}M"
    if n >= 1_000:
        return f"{n / 1_000:.1f}K"
    return str(n)
