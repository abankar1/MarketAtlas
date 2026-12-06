"""
Recorded research runs ("cassettes"), so a run can be replayed for free.

A live research run costs money and is never the same twice. A cassette is
the run as it happened: every message the Agent SDK streamed (lead and
researcher turns, tool calls, task events, the final result), when each one
arrived, and what the market data tools returned. Replaying feeds those
messages back through the same loop in orchestrator.run_research, so the
progress lines, the answer, the trail and the "numbers the team used" come
back exactly as recorded, without calling Claude, the database or Marketaux.

What replay does NOT do: re-run the agents. A cassette is a transcript of
what the team did for the prompts and data of that day. After changing a
prompt, an agent definition or a tool, re-record (python -m src.research.suite
--record --force) to see the new behaviour.

Replay fails loudly when a question has no cassette. Falling back to a live
run would spend money exactly when someone chose not to.

Files are JSON, one per question, named from the question:
    why-did-nvda-fall-last-week.3f2a9c1e.json
"""
from __future__ import annotations

import dataclasses
import datetime as dt
import decimal
import hashlib
import json
import re
from pathlib import Path
from typing import Any

FORMAT = 1
DEFAULT_DIR = Path(__file__).resolve().parents[2] / "tests" / "cassettes" / "research"

_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_DATETIME = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d+)?([+-]\d{2}:\d{2}|Z)?$")


class CassetteMissing(LookupError):
    """No recording for this question."""


def normalise(question: str) -> str:
    return " ".join(question.lower().split()).rstrip("?.! ")


def cassette_name(question: str) -> str:
    q = normalise(question)
    slug = re.sub(r"[^a-z0-9]+", "-", q).strip("-")[:60].rstrip("-") or "question"
    return f"{slug}.{hashlib.sha1(q.encode()).hexdigest()[:8]}.json"


def cassette_path(question: str, directory: str | Path | None = None) -> Path:
    return Path(directory or DEFAULT_DIR) / cassette_name(question)


# ---- values -----------------------------------------------------------------

def jsonable(value: Any) -> Any:
    """Plain JSON: dates as ISO strings, Decimals as floats, tuples as lists."""
    if isinstance(value, dict):
        return {str(k): jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [jsonable(v) for v in value]
    if isinstance(value, (dt.datetime, dt.date)):
        return value.isoformat()
    if isinstance(value, decimal.Decimal):
        return float(value)
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return jsonable(dataclasses.asdict(value))
    return value


def revive(value: Any) -> Any:
    """Undo jsonable for dates, so charts and tables get the types they had."""
    if isinstance(value, dict):
        return {k: revive(v) for k, v in value.items()}
    if isinstance(value, list):
        return [revive(v) for v in value]
    if isinstance(value, str):
        if _DATE.match(value):
            return dt.date.fromisoformat(value)
        if _DATETIME.match(value):
            return dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
    return value


# ---- SDK messages -----------------------------------------------------------

def dump_message(msg: Any) -> dict:
    """An SDK message (a dataclass, content blocks included) as tagged JSON."""
    def enc(v: Any) -> Any:
        if dataclasses.is_dataclass(v) and not isinstance(v, type):
            out = {"_type": type(v).__name__}
            for f in dataclasses.fields(v):
                out[f.name] = enc(getattr(v, f.name))
            return out
        if isinstance(v, dict):
            return {str(k): enc(x) for k, x in v.items()}
        if isinstance(v, (list, tuple)):
            return [enc(x) for x in v]
        return jsonable(v)
    return enc(msg)


def load_message(data: Any) -> Any:
    """Rebuild an SDK message from dump_message output."""
    import claude_agent_sdk as sdk

    def dec(v: Any) -> Any:
        if isinstance(v, dict) and "_type" in v:
            cls = getattr(sdk, v["_type"], None)
            fields = {k: dec(x) for k, x in v.items() if k != "_type"}
            if cls is None or not dataclasses.is_dataclass(cls):
                return fields
            known = {f.name for f in dataclasses.fields(cls)}
            return cls(**{k: x for k, x in fields.items() if k in known})
        if isinstance(v, dict):
            return {k: dec(x) for k, x in v.items()}
        if isinstance(v, list):
            return [dec(x) for x in v]
        return v
    return dec(data)


# ---- files ------------------------------------------------------------------

def _scrub(text: str) -> str:
    """The SDK's init message carries the working folder: keep the home path out."""
    return text.replace(str(Path.home()), "~")


def save(path: Path, cassette: dict) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(_scrub(json.dumps(cassette, indent=1, ensure_ascii=False)) + "\n")
    tmp.replace(path)
    return path


def load(question: str, directory: str | Path | None = None) -> dict:
    path = cassette_path(question, directory)
    if not path.exists():
        raise CassetteMissing(
            f"No recording for {question!r} (looked for {path.name}). Record it with "
            f'python -m src.research.suite --record --question "{question}"'
        )
    data = json.loads(path.read_text())
    if data.get("format") != FORMAT:
        raise CassetteMissing(f"{path.name} is format {data.get('format')}, expected {FORMAT}: re-record it")
    return data


def shelf(directory: str | Path | None = None) -> list[dict]:
    """Summary of every cassette on disk, newest first."""
    out = []
    for p in sorted(Path(directory or DEFAULT_DIR).glob("*.json")):
        try:
            d = json.loads(p.read_text())
        except (OSError, ValueError):
            continue
        out.append({
            "file": p.name, "question": d.get("question"), "recorded": d.get("recorded"),
            "model": d.get("model"), "cost_usd": (d.get("result") or {}).get("cost_usd"),
            "messages": len(d.get("messages") or []),
        })
    return sorted(out, key=lambda x: x["recorded"] or "", reverse=True)
