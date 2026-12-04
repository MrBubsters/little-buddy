"""Small HTTP API so a CLI on another machine can talk to the assistant (see buddyctl.py).

Off unless API_TOKEN is set. Every request needs `Authorization: Bearer <API_TOKEN>`.

    GET  /health            -> {"ok": bool, "checks": {...}}: Discord gateway, model endpoint latency, database,
                               ticket queue depth, calendar, GPU. Status 503 when a critical one is down.
    POST /ask {"text": ..}  -> {"reply": ..}   the message goes through the assistant like a Discord DM

Skills add their own routes with `api.add_routes([...])` from on_start (the delegate skill adds /tasks).
"""
import hmac

from aiohttp import web

import config
from core import health, router
from core.tools import ToolContext

_routes: dict[tuple[str, str], web.RouteDef] = {}
_runner: web.AppRunner | None = None
PUBLIC: set[str] = set()   # paths that do their own authentication (a webhook checking its signature)


def add_routes(routes: list[web.RouteDef]) -> None:
    for r in routes:
        _routes[(r.method, r.path)] = r


def _authorized(request: web.Request) -> bool:
    header = request.headers.get("Authorization", "")
    token = header[7:] if header.startswith("Bearer ") else ""
    return bool(config.API_TOKEN) and hmac.compare_digest(token, config.API_TOKEN)


@web.middleware
async def _auth(request: web.Request, handler):
    if request.path not in PUBLIC and not _authorized(request):
        return web.json_response({"error": "unauthorized"}, status=401)
    try:
        return await handler(request)
    except web.HTTPException:
        raise
    except (ValueError, KeyError, TypeError) as e:  # bad JSON, a non-numeric id, a missing field
        return web.json_response({"error": f"bad request: {e.__class__.__name__}: {e}"[:300]}, status=400)


async def _health(request: web.Request) -> web.Response:
    report = await health.check()
    status = 200 if report["ok"] else 503
    return web.json_response({**report, "model": config.LLM_MODEL}, status=status)


async def _ask(request: web.Request) -> web.Response:
    data = await request.json()
    text = (data.get("text") or "").strip()
    if not text:
        return web.json_response({"error": "text is required"}, status=400)
    ctx = ToolContext(conversation=data.get("conversation") or "main", frontend="api", speaker=config.owner())
    reply = await router.handle(text, ctx, {"reply_to": None}) or ""
    asked = router.pending_text(ctx)
    return web.json_response({"reply": (reply + "\n" + asked).strip() if asked else reply,
                              "pending": [{"id": a["id"], "summary": a["summary"]} for a in ctx.extra.get("pending", [])]})


def make_app() -> web.Application:
    app = web.Application(middlewares=[_auth])
    app.add_routes([web.get("/health", _health), web.post("/ask", _ask), *_routes.values()])
    return app


async def start() -> str | None:
    """Serve the API if API_TOKEN is set. Returns the address, or None when off."""
    global _runner
    if not config.API_TOKEN:
        return None
    _runner = web.AppRunner(make_app(), access_log=None)
    await _runner.setup()
    await web.TCPSite(_runner, config.API_HOST, config.API_PORT).start()
    return f"http://{config.API_HOST}:{config.API_PORT}"
