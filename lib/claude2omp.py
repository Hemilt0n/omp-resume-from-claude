#!/usr/bin/env python3
"""
claude2omp.py — Convert a Claude Code session JSONL into an omp session JSONL.

Claude Code stores sessions at:
    ~/.claude/projects/<-encoded-cwd>/<uuid>.jsonl

omp stores sessions at:
    ~/.omp/agent/sessions/<-encoded-cwd>/<ISO-timestamp>_<uuid>.jsonl

Both are JSONL, but the per-line schema differs. This converter:
  - linearizes Claude's parentUuid tree onto omp's parentId chain
  - maps Claude's tool_use/tool_result blocks onto omp's three-record
    shape (assistant toolCall block + tool_execution_start event +
    toolResult message)
  - maps Claude tool names (Bash/Read/...) to omp tool names (bash/read/...)
  - synthesizes the omp session header + status rows (thinking/model/tier)

Usage:
    python3 claude2omp.py <claude_session.jsonl> [--cwd PATH] [--out OUT.jsonl]
    python3 claude2omp.py <claude_session.jsonl> --install   # write into omp sessions dir

The result is a session omp can list and resume.
"""
import argparse
import json
import os
import random
import re
import sys
import uuid
from datetime import datetime, timezone


# ---- id helpers -----------------------------------------------------------

def hex8():
    return "%08x" % random.randint(0, 0xFFFFFFFF)


def new_uuid():
    return str(uuid.uuid4())


def iso_now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


# ---- tool name mapping ----------------------------------------------------

TOOL_MAP = {
    "Bash": "bash",
    "Read": "read",
    "Edit": "edit",
    "Write": "write",
    "Glob": "glob",
    "Grep": "grep",
    "Task": "task",
    "Agent": "task",
    "WebSearch": "web_search",
    "WebFetch": "web_fetch",
    "TodoWrite": "todo",
    "List": "read",
    "MultiEdit": "edit",
    "NotebookEdit": "edit",
    "Ask": "ask",
    "Skill": "skill",
}


def map_tool(name):
    """Claude tool name -> omp tool name. Unknown tools are lowercased as-is."""
    if name in TOOL_MAP:
        return TOOL_MAP[name]
    if name.startswith("mcp__"):
        # mcp__server__tool -> server_tool (omp surfaces mcp tools snake-cased)
        return name[len("mcp__"):].replace("__", "_").lower()
    return name.lower()


# ---- path encoding --------------------------------------------------------

def encode_cwd(cwd):
    """omp encodes cwd into a dir name: /Users/hang/tmp -> -Users-hang-tmp"""
    return cwd.replace("/", "-")


# ---- core conversion ------------------------------------------------------

def load_claude_session(path):
    rows = []
    with open(path, "r", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                rows.append(json.loads(line))
            except json.JSONDecodeError:
                continue
    return rows


def load_jsonl_prefix(path, max_bytes=256 * 1024):
    """Read enough leading JSONL records to inspect session metadata."""
    rows = []
    with open(path, "r", encoding="utf-8") as fh:
        preview = fh.read(max_bytes)
    for line in preview.splitlines():
        try:
            rows.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return rows


def linearize(rows):
    """Walk Claude's parentUuid tree from the last real message back to root,
    return the main branch in chronological order (root first)."""
    by_uuid = {}
    for r in rows:
        u = r.get("uuid")
        if u:
            by_uuid[u] = r
    if not by_uuid:
        return []

    # find a leaf: prefer a last-prompt's leafUuid, else the last assistant/user
    leaf = None
    for r in rows:
        if r.get("type") == "last-prompt" and r.get("leafUuid"):
            leaf = r["leafUuid"]
    if not leaf or leaf not in by_uuid:
        # pick the latest message by timestamp
        msgs = [r for r in rows if r.get("type") in ("user", "assistant")
                and isinstance(r.get("message"), dict)]
        msgs.sort(key=lambda r: r.get("timestamp", ""))
        if msgs:
            leaf = msgs[-1].get("uuid")

    chain = []
    seen = set()
    cur = leaf
    while cur and cur in by_uuid and cur not in seen:
        seen.add(cur)
        chain.append(by_uuid[cur])
        cur = by_uuid[cur].get("parentUuid")
    chain.reverse()
    return chain


def extract_text(content):
    """Pull concatenated text from a Claude content (string or block array)."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for p in content:
            if isinstance(p, dict) and p.get("type") == "text":
                parts.append(p.get("text", ""))
        return "\n".join(parts)
    return ""


def to_omp_content_text(content):
    """Normalize Claude content into omp's [{type:text, text}] shape."""
    return [{"type": "text", "text": extract_text(content)}]


def convert(claude_path, cwd=None, title=None, model="workbuddy/glm-5.2",
            thinking_level="high"):
    provider = model.split("/", 1)[0] if "/" in model else model
    rows = load_claude_session(claude_path)
    branch = linearize(rows)

    if not branch:
        raise ValueError("no conversational messages found in session")

    # infer cwd / title from the session rows
    if cwd is None:
        cwd = branch[0].get("cwd") or "/tmp"
    if title is None:
        for r in rows:
            if r.get("customTitle"):
                title = r["customTitle"]
                break
        if not title:
            title = "Imported from Claude Code"

    # Preserve source identity so repeated imports can reuse the same omp session.
    src_uuid = os.path.splitext(os.path.basename(claude_path))[0]
    source_path = os.path.realpath(claude_path)
    session_id = new_uuid()

    out = []
    ts0 = branch[0].get("timestamp") or iso_now()

    # 1) title row (omp writes this first, before the session header)
    out.append({
        "type": "title",
        "v": 1,
        "title": title,
        "source": "auto",
        "updatedAt": ts0,
        "pad": " " * 126,
    })

    # 2) session header
    out.append({
        "type": "session",
        "version": 3,
        "id": session_id,
        "timestamp": ts0,
        "cwd": cwd,
        "title": title,
        "titleSource": "auto",
        "claudeCodeImport": {
            "sourceSessionId": src_uuid,
            "sourcePath": source_path,
        },
    })

    prev = None

    # 2) status rows: thinking level, service tier, model
    h = hex8()
    out.append({
        "type": "thinking_level_change",
        "id": h, "parentId": prev,
        "timestamp": ts0,
        "thinkingLevel": thinking_level,
        "configured": thinking_level,
    })
    prev = h

    h = hex8()
    out.append({
        "type": "service_tier_change",
        "id": h, "parentId": prev,
        "timestamp": ts0,
        "serviceTier": None,
    })
    prev = h

    h = hex8()
    out.append({
        "type": "model_change",
        "id": h, "parentId": prev,
        "timestamp": ts0,
        "model": model,
        "role": "default",
    })
    prev = h

    # 3) build a tool_use_id -> name index for tool_result attribution
    toolname_by_id = {}
    for r in branch:
        msg = r.get("message", {})
        c = msg.get("content", "")
        if isinstance(c, list):
            for p in c:
                if isinstance(p, dict) and p.get("type") == "tool_use":
                    toolname_by_id[p.get("id")] = map_tool(p.get("name", "unknown"))

    # 4) walk the branch, emitting omp records
    for r in branch:
        role = r.get("message", {}).get("role")
        content = r.get("message", {}).get("content", "")
        ts = r.get("timestamp") or iso_now()

        if role == "user":
            if isinstance(content, str):
                mid = hex8()
                out.append({
                    "type": "message",
                    "id": mid, "parentId": prev,
                    "timestamp": ts,
                    "message": {
                        "role": "user",
                        "content": to_omp_content_text(content),
                        "timestamp": int(datetime.fromisoformat(
                            ts.replace("Z", "+00:00")).timestamp()) if ts else 0,
                    },
                })
                prev = mid
            elif isinstance(content, list):
                # split text vs tool_result blocks
                texts = [p.get("text", "") for p in content
                         if isinstance(p, dict) and p.get("type") == "text"
                         and p.get("text", "").strip()]
                trs = [p for p in content
                       if isinstance(p, dict) and p.get("type") == "tool_result"]

                if texts:
                    mid = hex8()
                    out.append({
                        "type": "message",
                        "id": mid, "parentId": prev,
                        "timestamp": ts,
                        "message": {
                            "role": "user",
                            "content": [{"type": "text", "text": "\n".join(texts)}],
                            "timestamp": _epoch(ts),
                        },
                    })
                    prev = mid

                for tr in trs:
                    tcid = tr.get("tool_use_id", hex8())
                    tname = toolname_by_id.get(tcid) or "unknown"
                    rc = tr.get("content", "")
                    if isinstance(rc, list):
                        rtext = "\n".join(p.get("text", "") for p in rc
                                          if isinstance(p, dict) and p.get("type") == "text")
                    else:
                        rtext = str(rc)
                    mid = hex8()
                    out.append({
                        "type": "message",
                        "id": mid, "parentId": prev,
                        "timestamp": ts,
                        "message": {
                            "role": "toolResult",
                            "toolCallId": tcid,
                            "toolName": tname,
                            "content": [{"type": "text", "text": rtext}],
                            "details": {},
                            "isError": bool(tr.get("is_error", False)),
                            "timestamp": _epoch(ts),
                        },
                    })
                    prev = mid

        elif role == "assistant":
            blocks = []
            tool_uses = []
            if isinstance(content, str):
                blocks.append({"type": "text", "text": content})
            elif isinstance(content, list):
                for p in content:
                    if not isinstance(p, dict):
                        continue
                    t = p.get("type")
                    if t == "text":
                        if p.get("text", "").strip():
                            blocks.append({"type": "text", "text": p["text"]})
                    elif t == "thinking":
                        blocks.append({
                            "type": "thinking",
                            "thinking": p.get("thinking", ""),
                            "thinkingSignature": "reasoning_content",
                        })
                    elif t == "tool_use":
                        tname = map_tool(p.get("name", "unknown"))
                        args = p.get("input", {}) or {}
                        blocks.append({
                            "type": "toolCall",
                            "id": p.get("id", hex8()),
                            "name": tname,
                            "arguments": args,
                            "partialArgs": json.dumps(args, ensure_ascii=False),
                            "streamIndex": len(tool_uses),
                        })
                        intent = args.get("description") or args.get("i") or args.get("intent") or ""
                        tool_uses.append((p.get("id", hex8()), tname, args, ts, intent))

            if blocks:
                mid = hex8()
                out.append({
                    "type": "message",
                    "id": mid, "parentId": prev,
                    "timestamp": ts,
                    "message": {
                        "role": "assistant",
                        "content": blocks,
                        "model": model,
                        "provider": provider,
                        "stopReason": "toolUse" if tool_uses else "end_turn",
                        "usage": {"input": 0, "output": 0, "cacheRead": 0,
                                  "cacheWrite": 0, "totalTokens": 0,
                                  "reasoningTokens": 0, "premiumRequests": 0,
                                  "cost": {"input": 0, "output": 0, "cacheRead": 0,
                                           "cacheWrite": 0, "total": 0}},
                        "timestamp": _epoch(ts),
                    },
                })
                prev = mid

            # one tool_execution_start per tool_use, chained after the assistant msg
            for tcid, tname, targs, tts, tintent in tool_uses:
                h = hex8()
                out.append({
                    "type": "custom",
                    "customType": "tool_execution_start",
                    "data": {
                        "toolCallId": tcid,
                        "toolName": tname,
                        "startedAt": tts,
                        "args": targs,
                        "intent": tintent,
                    },
                    "id": h, "parentId": prev,
                    "timestamp": tts,
                })
                prev = h

    return out, cwd


def _epoch(ts):
    try:
        return int(datetime.fromisoformat(ts.replace("Z", "+00:00")).timestamp())
    except Exception:
        return 0


def install_path(cwd, session_id):
    """Compute the omp sessions file path for a given cwd."""
    base = os.path.expanduser("~/.omp/agent/sessions")
    folder = os.path.join(base, encode_cwd(cwd))
    os.makedirs(folder, exist_ok=True)
    ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H-%M-%S-%f")[:-3] + "Z"
    return os.path.join(folder, f"{ts}_{session_id}.jsonl")


def _comparable_import(records):
    """Remove generated/session-specific fields before comparing imports."""
    comparable = []
    for record in records:
        if (record.get("type") == "custom"
                and record.get("customType") == "claude_code_import"):
            continue
        normalized = json.loads(json.dumps(record))
        normalized.pop("id", None)
        normalized.pop("parentId", None)
        if normalized.get("type") == "session":
            normalized.pop("id", None)
            normalized.pop("claudeCodeImport", None)
        if normalized.get("type") == "model_change":
            normalized.pop("model", None)
        message = normalized.get("message")
        if isinstance(message, dict) and message.get("role") == "assistant":
            message.pop("model", None)
            message.pop("provider", None)
        comparable.append(normalized)
    return comparable


def stamp_import_header(path, source_id, source_path):
    """Add durable source identity to an exact legacy import match."""
    with open(path, "r", encoding="utf-8") as fh:
        lines = fh.readlines()
    for index, line in enumerate(lines):
        try:
            record = json.loads(line)
        except json.JSONDecodeError:
            continue
        if record.get("type") != "session":
            continue
        record["claudeCodeImport"] = {
            "sourceSessionId": source_id,
            "sourcePath": source_path,
        }
        lines[index] = json.dumps(record, ensure_ascii=False) + "\n"
        temporary = f"{path}.claude-import-{os.getpid()}.tmp"
        with open(temporary, "w", encoding="utf-8") as fh:
            fh.writelines(lines)
        os.replace(temporary, path)
        return


def find_existing_import(cwd, claude_path, records):
    """Find a prior import by marker, with exact legacy-output fallback."""
    folder = os.path.expanduser(
        os.path.join("~/.omp/agent/sessions", encode_cwd(cwd)))
    if not os.path.isdir(folder):
        return None

    source_id = os.path.splitext(os.path.basename(claude_path))[0]
    source_path = os.path.realpath(claude_path)
    expected_legacy = _comparable_import(records)
    expected_header = next(
        (row for row in records if row.get("type") == "session"), {})
    candidates = (
        os.path.join(folder, name)
        for name in sorted(os.listdir(folder), reverse=True)
        if name.endswith(".jsonl")
    )
    for candidate in candidates:
        candidate_records = load_jsonl_prefix(candidate)
        header = next(
            (row for row in candidate_records if row.get("type") == "session"),
            None)
        marker = next((
            row for row in candidate_records
            if row.get("type") == "custom"
            and row.get("customType") == "claude_code_import"
        ), None)
        identity = header.get("claudeCodeImport") if header else None
        if not isinstance(identity, dict) and marker:
            identity = marker.get("data")
        if isinstance(identity, dict):
            marker_path = identity.get("sourcePath")
            same_path = (isinstance(marker_path, str) and marker_path
                         and os.path.realpath(marker_path) == source_path)
            if (identity.get("sourceSessionId") == source_id or same_path) and header:
                return candidate, header.get("id")
            continue
        if not header or any(
                header.get(key) != expected_header.get(key)
                for key in ("timestamp", "cwd", "title")):
            continue
        if _comparable_import(load_claude_session(candidate)) == expected_legacy:
            stamp_import_header(candidate, source_id, source_path)
            return candidate, header.get("id")
    return None


def main():
    ap = argparse.ArgumentParser(description="Convert Claude Code session JSONL to omp session JSONL")
    ap.add_argument("session", help="path to Claude session .jsonl")
    ap.add_argument("--cwd", default=None, help="override session cwd")
    ap.add_argument("--title", default=None, help="override session title")
    ap.add_argument("--model", default="workbuddy/glm-5.2", help="omp model id for model_change")
    ap.add_argument("--thinking", default="high", choices=["off", "low", "medium", "high", "xhigh"])
    ap.add_argument("--out", default=None, help="write to this file (default: stdout)")
    ap.add_argument("--install", action="store_true",
                    help="write into ~/.omp/agent/sessions/<cwd>/ so omp can resume it")
    ap.add_argument("--json", action="store_true",
                    help="emit a machine-readable result object")
    args = ap.parse_args()

    records, cwd = convert(
        args.session, cwd=args.cwd, title=args.title,
        model=args.model, thinking_level=args.thinking,
    )

    session_id = next((r["id"] for r in records if r.get("type") == "session"), "")
    payload = "\n".join(json.dumps(r, ensure_ascii=False) for r in records) + "\n"

    if args.install:
        existing = find_existing_import(cwd, args.session, records)
        reused = existing is not None
        if existing:
            target, session_id = existing
        else:
            target = install_path(cwd, session_id)
            with open(target, "w", encoding="utf-8") as fh:
                fh.write(payload)
        result = {
            "path": target,
            "session_id": session_id,
            "records": len(records),
            "cwd": cwd,
            "reused": reused,
        }
        if args.json:
            print(json.dumps(result, ensure_ascii=False))
        else:
            print(f"installed: {target}", file=sys.stderr)
            print(f"session_id: {session_id}", file=sys.stderr)
            print(f"records: {len(records)}", file=sys.stderr)
            print(f"cwd: {cwd}", file=sys.stderr)
    elif args.out:
        with open(args.out, "w", encoding="utf-8") as fh:
            fh.write(payload)
        print(f"wrote {len(records)} records -> {args.out}", file=sys.stderr)
    else:
        sys.stdout.write(payload)


if __name__ == "__main__":
    main()
