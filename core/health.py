"""Health of every moving part, for `GET /health` and the `!health` command.

    report = await health.check()   # {"ok": bool, "checks": {"discord": {...}, "llm": {...}, "db": {...}, ...}}
"""
import asyncio
import shutil
import time

import config
from core import db, llm, skills
from core.app import app

STARTED = time.time()


async def _gpu() -> dict | None:
    """VRAM use, when nvidia-smi is around: a model spilling into system RAM is the usual cause of slow replies."""
    if not shutil.which("nvidia-smi"):
        return None
    try:
        proc = await asyncio.create_subprocess_exec(
            "nvidia-smi", "--query-gpu=name,memory.used,memory.total,temperature.gpu", "--format=csv,noheader,nounits",
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
        out, _ = await asyncio.wait_for(proc.communicate(), 5)
        gpus = []
        for line in out.decode().strip().splitlines():
            name, used, total, temp = [x.strip() for x in line.split(",")]
            gpus.append({"name": name, "vram_used_mb": int(used), "vram_total_mb": int(total), "temp_c": int(temp)})
        return {"ok": True, "gpus": gpus} if gpus else None
    except Exception:  # noqa: BLE001
        return None


def _db() -> dict:
    started = time.monotonic()
    try:
        db.conn.execute("SELECT 1").fetchone()
        mode = db.conn.execute("PRAGMA journal_mode").fetchone()[0]
        return {"ok": True, "latency_ms": round((time.monotonic() - started) * 1000, 2), "journal_mode": mode}
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "error": repr(e)[:200]}


async def check() -> dict:
    checks = {"frontend": app.health(), "llm": await llm.ping(), "db": _db()}
    checks["llm"].update(model=config.LLM_MODEL, context=config.LLM_CONTEXT, requests=llm.STATS["requests"],
                         retries=llm.STATS["retries"], errors=llm.STATS["errors"],
                         last_reply_s=llm.STATS["last_latency"], last_prompt_tokens=llm.STATS["last_prompt_tokens"])
    for name, fn in skills.hooks("health"):  # skills report their own state (queue depth, calendar, ...)
        try:
            checks[name] = await skills.call(fn)
        except Exception as e:  # noqa: BLE001
            checks[name] = {"ok": False, "error": repr(e)[:200]}
    gpu = await _gpu()
    if gpu:
        checks["gpu"] = gpu
    from core import confirm
    checks["confirmations"] = {"ok": True, "pending": len(confirm.pending())}
    critical = ("frontend", "llm", "db")
    return {"ok": all(checks[c].get("ok", True) for c in critical), "uptime_s": round(time.time() - STARTED),
            "skills": list(skills.SKILLS), "checks": checks}


def render(report: dict) -> str:
    """The report as a few Discord lines."""
    def mark(c: dict) -> str:
        return "✅" if c.get("ok", True) else "❌"
    c = report["checks"]
    up = report["uptime_s"]
    lines = [f"**Health** {'✅ all good' if report['ok'] else '❌ something needs attention'} · up "
             f"{up // 3600}h {up % 3600 // 60}m"]
    f = c["frontend"]
    lines.append(f"{mark(f)} {f.get('frontend', 'front-end')}: " + (
        f"connected, {f['latency_ms']} ms" if f.get("latency_ms") is not None else f.get("error") or "running"))
    m = c["llm"]
    lines.append(f"{mark(m)} model {m['model']}: " + (
        f"reachable in {m['latency_ms']} ms" + ("" if m.get("loaded", True) else ", not loaded (first reply will be slow)")
        + (f", last reply {m['last_reply_s']} s" if m.get("last_reply_s") else "")
        + f", {m['requests']} requests, {m['retries']} retried, {m['errors']} failed"
        if m.get("ok") else m.get("error", "unreachable")))
    d = c["db"]
    lines.append(f"{mark(d)} database: " + (f"{d['latency_ms']} ms, {d['journal_mode']} mode" if d.get("ok") else d.get("error", "")))
    for name, s in c.items():
        if name in ("frontend", "llm", "db", "gpu", "confirmations"):
            continue
        lines.append(f"{mark(s)} {name}: {s.get('summary') or s.get('error') or 'ok'}")
    for g in (c.get("gpu") or {}).get("gpus", []):
        pct = g["vram_used_mb"] / max(g["vram_total_mb"], 1)
        lines.append(f"{'⚠️' if pct > 0.95 else '✅'} {g['name']}: {g['vram_used_mb'] / 1024:.1f} / "
                     f"{g['vram_total_mb'] / 1024:.1f} GB VRAM, {g['temp_c']}°C")
    if c["confirmations"]["pending"]:
        lines.append(f"🔐 {c['confirmations']['pending']} action(s) waiting for your OK (`!pending`)")
    return "\n".join(lines)
