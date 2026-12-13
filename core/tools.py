"""Tool registry: plain Python functions the model can call.

    from typing import Annotated, Literal
    from core.tools import tool

    @tool(writes=True)
    def water_plant(name: Annotated[str, "which plant"], amount: Literal["sip", "soak"] = "sip") -> str:
        '''Log that a plant was watered.'''
        ...

The JSON schema is generated from the signature: type hints give types, `Literal` gives enums,
`Annotated[..., "text"]` gives descriptions, and parameters without defaults are required.
A parameter named `ctx` receives the ToolContext (who is asking, in which mode, ...).
Only the owner can use a tool unless it is registered with `owner_only=False` (then guests can too).
Functions may be sync or async. Return a short string the model can read.
"""
import difflib
import inspect
import json
import re
import types
import typing
from dataclasses import dataclass, field
from typing import Annotated, Any, Callable, Literal, get_args, get_origin

from core import areas


@dataclass
class ToolContext:
    """Who is talking and how. Passed to tools, prompt sections and hooks."""
    conversation: str = "main"   # chat-history thread id
    speaker: str = ""            # display name of whoever said it
    is_owner: bool = True        # False for someone other than the owner (owner_only tools are hidden)
    mode: str = "text"           # "text", "scheduled" (a job the agent set up), or a mode a front-end adds
    frontend: str = "discord"    # which interface the message came from
    area: str = ""               # "main", "work" or "personal" (see core/areas.py); "" = every skill
    extra: dict = field(default_factory=dict)


@dataclass
class Tool:
    name: str
    description: str
    parameters: dict
    fn: Callable
    skill: str = ""
    writes: bool = False        # changes state: the result is shown to the user as a receipt
    owner_only: bool = True     # hidden from guests unless False
    enabled: Callable[[], bool] | None = None
    wants_ctx: bool = False
    accepts_any: bool = False
    # High-impact calls: confirm(args, ctx) returns a one-line question when the owner must say yes
    # first (see core/confirm.py), or None when this particular call can just run.
    confirm: Callable[[dict, "ToolContext"], str | None] | None = None
    aliases: dict = field(default_factory=dict)   # argument names models tend to invent -> the real name

    def schema(self) -> dict:
        return {"type": "function", "function": {
            "name": self.name, "description": self.description, "parameters": self.parameters}}

    def is_enabled(self) -> bool:
        return self.enabled() if self.enabled else True

    def _key(self, k: str, props: dict, taken: set[str]) -> str | None:
        """The parameter an argument name means. Small models write "due", "dueDate" or "date" for due_at."""
        if k in props:
            return k
        flat = lambda x: re.sub(r"[^a-z0-9]", "", x.lower())  # noqa: E731
        want = flat(k)
        alias = self.aliases.get(k) or self.aliases.get(want)
        if alias in props and alias not in taken:
            return alias
        names = [p for p in props if p not in taken]
        exact = [p for p in names if flat(p) == want]
        if exact:
            return exact[0]
        partial = [p for p in names if want and (flat(p).startswith(want) or want.startswith(flat(p)))]
        if len(partial) == 1:
            return partial[0]
        close = difflib.get_close_matches(want, [flat(p) for p in names], n=2, cutoff=0.75)
        if len(close) == 1:
            return next(p for p in names if flat(p) == close[0])
        return None

    def _coerce(self, args: dict) -> dict:
        """Forgiving reading of what the model sent: fix names, types and enum spellings where the
        meaning is clear; anything still wrong is reported by `_problems` so the model can retry."""
        props = self.parameters.get("properties", {})
        required = self.parameters.get("required", [])
        if isinstance(args, str):  # arguments sent as a JSON string
            try:
                args = json.loads(args)
            except ValueError:
                args = {}
        if not isinstance(args, dict):
            args = {}
        if set(args) == {"arguments"} and isinstance(args["arguments"], dict):
            args = args["arguments"]  # {"arguments": {...}} wrapped once more
        out = {}
        given = set(args) & set(props)
        for k, v in args.items():
            if isinstance(v, str):
                v = v.strip()
            if v is None or v == "":
                continue  # small models often send empty strings for arguments they don't need
            name = self._key(k, props, given | set(out)) if k not in props else k
            if name is None:
                if self.accepts_any:
                    out[k] = v
                continue  # an invented argument
            if isinstance(v, str) and name not in required and v.lower() in ("null", "none", "n/a", "undefined"):
                continue
            spec = props.get(name, {})
            t = spec.get("type")
            try:
                if t == "integer" and not isinstance(v, bool) and not isinstance(v, int):
                    if isinstance(v, float) and v.is_integer():
                        v = int(v)
                    else:
                        m = re.search(r"-?\d+", str(v))
                        v = int(m[0]) if m and len(re.findall(r"\d+", str(v))) == 1 else v
                elif t == "number" and not isinstance(v, (int, float)):
                    v = float(str(v).replace(",", ""))
                elif t == "boolean" and isinstance(v, str):
                    v = v.lower() in ("true", "1", "yes", "y", "on")
                elif t == "string" and not isinstance(v, str):
                    v = json.dumps(v) if isinstance(v, (dict, list)) else str(v)
            except (TypeError, ValueError):
                pass  # reported below
            if "enum" in spec and isinstance(v, str):
                v = _enum(v, spec["enum"])
            out[name] = v
        return out

    def _problems(self, args: dict) -> list[str]:
        """What's still wrong after coercion, in words the model can act on."""
        props = self.parameters.get("properties", {})
        bad = []
        for k, v in args.items():
            spec = props.get(k)
            if not spec:
                continue
            if "enum" in spec and v not in spec["enum"]:
                bad.append(f"{k}={v!r} isn't allowed; use one of: {', '.join(map(str, spec['enum']))}")
            elif spec.get("type") == "integer" and (isinstance(v, bool) or not isinstance(v, int)):
                bad.append(f"{k}={v!r} must be a whole number")
            elif spec.get("type") == "number" and (isinstance(v, bool) or not isinstance(v, (int, float))):
                bad.append(f"{k}={v!r} must be a number")
        return bad

    async def run(self, args: dict, ctx: ToolContext) -> str:
        args = self._coerce(args)
        missing = [r for r in self.parameters.get("required", []) if r not in args]
        if missing:
            return f"Error: missing required argument(s): {', '.join(missing)}"
        bad = self._problems(args)
        if bad:
            return "Error: " + "; ".join(bad) + ". Fix the argument(s) and call again."
        if self.confirm and not ctx.extra.get("confirmed"):
            question = self.confirm(dict(args), ctx)
            if inspect.isawaitable(question):
                question = await question
            if question:
                from core import confirm
                action = confirm.request(self.name, args, ctx, question)
                return (f"{confirm.PREFIX} #{action['id']}: {question} NOT done yet: the owner has been asked to "
                        f"confirm (buttons, or `!confirm {action['id']}`). Tell them it's waiting for their OK.")
        if self.wants_ctx:
            args["ctx"] = ctx
        result = self.fn(**args)
        if inspect.isawaitable(result):
            result = await result
        if result is None:
            return "OK."
        return result if isinstance(result, str) else json.dumps(result, default=str)


def _enum(value: str, options: list):
    """The allowed option a value means ('Work' -> 'work', 'tasks' -> 'task', 'week' -> 'weekly')."""
    strs = [o for o in options if isinstance(o, str)]
    low = value.strip().lower()
    for o in strs:
        if o.lower() == low:
            return o
    flat = re.sub(r"[^a-z0-9]", "", low)
    for o in strs:
        fo = re.sub(r"[^a-z0-9]", "", o.lower())
        if fo and (fo == flat or fo + "s" == flat or fo == flat + "s"):
            return o
    starts = [o for o in strs if len(flat) >= 3 and (o.lower().startswith(flat) or flat.startswith(o.lower()))]
    if len(starts) == 1:
        return starts[0]
    close = difflib.get_close_matches(low, [o.lower() for o in strs], n=2, cutoff=0.8)
    if len(close) == 1:
        return next(o for o in strs if o.lower() == close[0])
    return value


_JSON_TYPES = {str: "string", int: "integer", float: "number", bool: "boolean"}


def _schema_for(hint: Any) -> dict:
    desc = None
    if get_origin(hint) is Annotated:
        hint, *meta = get_args(hint)
        desc = next((m for m in meta if isinstance(m, str)), None)
    if get_origin(hint) in (typing.Union, types.UnionType):  # Optional[T] / T | None
        hint = next(a for a in get_args(hint) if a is not type(None))
    if get_origin(hint) is Literal:
        values = list(get_args(hint))
        s = {"type": _JSON_TYPES.get(type(values[0]), "string"), "enum": values}
    elif get_origin(hint) in (list, tuple) or hint in (list, tuple):
        inner = get_args(hint)
        s = {"type": "array", "items": _schema_for(inner[0]) if inner else {"type": "string"}}
    elif hint is dict or get_origin(hint) is dict:
        s = {"type": "object"}
    else:
        s = {"type": _JSON_TYPES.get(hint, "string")}
    if desc:
        s["description"] = desc
    return s


def build_tool(fn: Callable, *, name: str | None = None, description: str | None = None, writes=False,
               owner_only=True, enabled=None, confirm=None, aliases: dict | None = None) -> Tool:
    sig = inspect.signature(fn)
    hints = typing.get_type_hints(fn, include_extras=True)
    props, required, wants_ctx, accepts_any = {}, [], False, False
    for p in sig.parameters.values():
        if p.name == "ctx":
            wants_ctx = True
            continue
        if p.kind == p.VAR_KEYWORD:
            accepts_any = True
            continue
        props[p.name] = _schema_for(hints.get(p.name, str))
        if p.default is p.empty:
            required.append(p.name)
    doc = inspect.getdoc(fn) or ""
    description = description or doc.split("\n\n")[0].replace("\n", " ").strip() or fn.__name__
    module = fn.__module__ or ""
    skill = module.split(".")[1] if module.startswith("skills.") and "." in module else module
    return Tool(name or fn.__name__, description, {"type": "object", "properties": props, "required": required},
                fn, skill, writes, owner_only, enabled, wants_ctx, accepts_any, confirm, dict(aliases or {}))


class Registry:
    def __init__(self):
        self.tools: dict[str, Tool] = {}

    def add(self, t: Tool) -> Tool:
        if t.name in self.tools and self.tools[t.name].fn is not t.fn:
            print(f"[tools] '{t.name}' from {t.skill} replaces the one from {self.tools[t.name].skill}")
        self.tools[t.name] = t
        return t

    def remove_skill(self, skill: str) -> None:
        for n in [n for n, t in self.tools.items() if t.skill == skill]:
            del self.tools[n]

    def available(self, ctx: ToolContext) -> list[Tool]:
        return [t for t in self.tools.values() if t.is_enabled() and (ctx.is_owner or not t.owner_only)
                and areas.allows(ctx.area, t.skill)]

    def get(self, name: str) -> Tool | None:
        return self.tools.get(name)

    def resolve(self, name: str, ctx: ToolContext) -> Tool | None:
        """The tool a (possibly misspelled) name means: 'addItem', 'planner.add_item', 'add-item', 'add_items'."""
        t = self.tools.get(name)
        if t:
            return t
        flat = lambda x: re.sub(r"[^a-z0-9]", "", x.lower())  # noqa: E731
        want = flat(str(name).split(".")[-1].split(":")[-1])
        names = {flat(x.name): x for x in self.available(ctx)}
        if want in names:
            return names[want]
        close = difflib.get_close_matches(want, list(names), n=2, cutoff=0.85)
        return names[close[0]] if len(close) == 1 else None

    async def run(self, name: str, args: dict, ctx: ToolContext) -> str:
        result = await self._run(name, args, ctx)
        from core import db
        t = self.resolve(name, ctx)
        if t is None or t.writes or result.startswith("Error"):  # reads that worked aren't worth a line each
            db.audit(f"tool:{t.name if t else name}", args if isinstance(args, (dict, str)) else str(args), result,
                     not result.startswith("Error"), ctx.conversation, ctx.speaker or ctx.frontend)
        return result

    async def _run(self, name: str, args: dict, ctx: ToolContext) -> str:
        t = self.resolve(name, ctx)
        if not t or not t.is_enabled():
            return f"Error: unknown tool '{name}'. Available: {', '.join(x.name for x in self.available(ctx))}"
        if t.owner_only and not ctx.is_owner:
            return "Error: only the owner can do that."
        if not areas.allows(ctx.area, t.skill):
            return f"Error: '{t.name}' isn't available in this channel."
        try:
            return await t.run(args, ctx)
        except Exception as e:  # report back so the model can correct itself
            return f"Error: {e.__class__.__name__}: {e}"


REGISTRY = Registry()


def tool(fn: Callable | None = None, **opts):
    """Register a function as a tool. Usable bare (`@tool`) or with options (`@tool(writes=True)`)."""
    def wrap(f):
        REGISTRY.add(build_tool(f, **opts))
        return f
    return wrap(fn) if fn else wrap
