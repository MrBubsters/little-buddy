"""Planner skill: events, deadlines, tasks and reminders, the morning digest, and Google Calendar sync."""
import asyncio
import re
import time
from datetime import timedelta
from typing import Annotated, Literal

import config
from core import areas, db, skills
from core.app import app
from core.skills import command
from core.tools import ToolContext, tool
from skills.planner import gcal, store

Kind = Literal["event", "deadline", "task", "reminder"]
Category = Literal["work", "social", "personal"]
Recurrence = Literal["none", "daily", "weekdays", "weekly", "monthly", "yearly"]
When = Annotated[str, f"Local time: {db.WHEN_HELP}. A date alone = all-day event. Omit if no date."]
RemindAt = Annotated[str, f"When to ping: {db.WHEN_HELP}. Omit for the default."]


def _norm(ts: str | None, said: str = "") -> str | None:
    """A time as 'YYYY-MM-DD[ HH:MM]'. Midnight nobody asked for is a date with no time (models pad "tomorrow"
    to "… 00:00", which would file a task at midnight instead of on the day)."""
    if not ts:
        return None
    out = db.normalize(ts)
    if out.endswith(" 00:00") and not re.search(r"midnight|\b12\s*a\.?m|\b0?0:00\b", (said or str(ts)).lower()):
        out = out[:10]
    return out

GUIDE = """Planner (events, deadlines, tasks, reminders):
- When {owner} mentions something they want kept or reminded about, call add_item. Resolve relative dates \
with the calendar below. For times, prefer passing \
the user's own words ('friday 5pm', 'tomorrow 9am', 'in 2 hours'): the tool works out the exact date.
- kind: something that HAPPENS at a time (appointment, meeting, party, trip) is an 'event' (events go to Google \
Calendar). A 'deadline' is when something is due, a 'task' is something to do, a 'reminder' is just a nudge.
- category: 'work' for anything job-related; 'social' for friends, family and things with others; 'personal' \
for errands, health, chores, bills and self-care.
- If they describe an event AND something to prepare for it, add both: the event, and a task with remind_at.
- Ongoing work (projects, tickets, to-dos) goes here as one 'task' per piece of work, with no date unless \
there's a deadline and its current status in notes. Never keep a task list in memory: memories can't be checked off.
- When {owner} says something is finished (in passing, in a check-in, by name or description), call \
complete_item for EACH open item it covers. They don't need to give an id: pass words from the title. When \
a task progresses but isn't finished, update_item its notes.
- "close", "done", "finished", "check off", "resolve", "knock out" all mean complete_item. delete_item is only for \
"delete", "remove", "cancel" or "scrap". Only delete items {owner} pointed at by id or title; "ticket 3" is a \
coding ticket, not an item. Deleted items can be brought back with `!restore <id>`.
- A bare number ("close 3", "push 2 to Friday") is an item id or a position in the list you last showed. The context \
block says which item each number means: pass that '#id'.
- When you list items, keep each one's #id in front so {owner} can refer to it.
- title, notes and dates come from {owner}'s words. Leave notes empty unless they gave details; never make up a \
description, a date or a time.
- The open items are the only source of truth for what's outstanding. To answer "what's left to do?", call \
list_items (days_ahead 30) and answer from its result, not from memories or earlier chat.
- For what {owner} did, finished or accomplished (today, this week, ...), call recap and answer only from its \
result. Never present open tasks or upcoming events as accomplishments.
- Every dated item says how far it is from today ("tomorrow", "2 days ago"). Trust those labels instead of \
working out dates yourself.
- Call list_items to look further ahead.
- 📆 marks items synced with Google Calendar; changes to them update Google too. Only say something is on Google \
Calendar if a tool result said so or it's marked 📆.
- The schedule is one part of {owner}'s life, not the topic of every conversation. Bring it up when they ask, \
when it bears on what they're talking about, or when something is starting soon."""


# ---------- grounding: what the model passes is checked against what was actually said ----------
_TIMEY = re.compile(
    r"\d|\b(?:today|tonight|tomorrow|tmrw|tmr|morning|afternoon|evening|night|noon|midnight|lunch|eod|eow|eom|"
    r"week|weekend|month|year|daily|weekly|monthly|yearly|later|soon|now|next|end of|"
    r"mon|tue|tues|wed|thu|thur|thurs|fri|sat|sun|monday|tuesday|wednesday|thursday|friday|saturday|sunday|"
    r"jan|feb|mar|apr|may|jun|jul|aug|sep|sept|oct|nov|dec|january|february|march|april|june|july|august|"
    r"september|october|november|december)\b", re.I)
_STOP = set("""the a an and or of to for on in at with my our your their is was are were be been it this that these those
as by from into about so if then than them they he she we you i me up out not no do does did have has had will would
can could should may might must also just more most some any all each new make sure ensure including such""".split())


def _said(ctx: ToolContext | None) -> str:
    """The user's own message this turn ('' for scheduled jobs and direct calls: nothing to check against)."""
    if ctx is None or ctx.mode != "text":
        return ""
    return str(ctx.extra.get("user_text") or "")


def _content_words(text: str) -> set[str]:
    return {w for w in re.findall(r"[a-z0-9]+", (text or "").lower()) if w not in _STOP and len(w) > 2}


def _grounded_notes(notes: str, title: str, said: str) -> str:
    """Notes as given, or '' when the model made them up (small models pad items with invented descriptions)."""
    if not notes or not said:
        return notes
    words = {w for w in _content_words(notes) - _content_words(title) - _LABELS
             if not _TIMEY.fullmatch(w) and w not in ("need", "needs", "remember", "call", "dont", "forget")}
    if len(words) < 2:
        return ""  # the title again in other words ("Personal event: Holiday party.")
    heard = _content_words(said)
    backed = sum(1 for w in words if any(store._same(w, h) for h in heard))
    return notes if backed / len(words) >= 0.4 else ""


_LABELS = {"personal", "work", "social", "event", "task", "reminder", "deadline", "item", "todo"}
_NAMED_CATEGORY = re.compile(r"\b(personal|work|social)\s+(?:task|event|reminder|deadline|item|todo|to-do|thing|"
                             r"appointment|meeting|calendar|list)\b", re.I)


def _category(category: str, ctx: ToolContext | None, said: str) -> str:
    """The category the user named ("a personal event") wins; in an area channel the area decides the rest."""
    area = ctx.area if ctx and areas.split() else ""
    low = said.lower()
    named = {m.lower() for m in _NAMED_CATEGORY.findall(said)}
    if len(named) == 1:
        return named.pop()
    if area == "work" and category != "work" and not re.search(r"\b(personal|social|home|family|friends?)\b", low):
        return "work"
    if area == "personal" and category == "work" and not re.search(r"\b(work|job|office)\b", low):
        return "personal"
    return category


# ---------- tools ----------
_ADD_ALIASES = {"name": "title", "task": "title", "text": "title", "summary": "title", "what": "title",
                "type": "kind", "due": "due_at", "date": "due_at", "when": "due_at", "time": "due_at",
                "datetime": "due_at", "start": "due_at", "deadline": "due_at", "duedate": "due_at",
                "remind": "remind_at", "reminder": "remind_at", "remindat": "remind_at", "repeat": "recurrence",
                "repeats": "recurrence", "description": "notes", "note": "notes", "details": "notes"}


@tool(writes=True, aliases=_ADD_ALIASES)
async def add_item(title: str, kind: Kind, category: Category, due_at: When = None, remind_at: RemindAt = None,
                   recurrence: Recurrence = "none", notes: str = "", ctx: ToolContext = None) -> str:
    """Save an event, deadline, task or reminder. Dated events also go to Google Calendar."""
    said = _said(ctx)
    dropped = []
    if said and not re.match(r"\[[^\]]+ logged\]", said):
        words = _content_words(title) - _LABELS
        heard = _content_words(said)
        extra = sorted(w for w in words if not any(store._same(w, h) for h in heard))
        if words and len(extra) / len(words) > 0.34 and not ctx.extra.get("title_warned"):
            ctx.extra["title_warned"] = True  # once: if the model insists, it knows something we don't
            raise ValueError(f"the title adds things {config.owner()} didn't say ({', '.join(extra[:5])}). Call again "
                             f"with a title made only from their words.")
        if (due_at or remind_at) and not _TIMEY.search(said):
            due_at = remind_at = None  # no date or time was mentioned: the model invented one
            dropped.append("no date was given, so none was set")
        kept = _grounded_notes(notes, title, said)
        if notes and not kept:
            dropped.append("notes left empty (none were given)")
        notes = kept
        category = _category(category, ctx, said)
    due_at, remind_at = _norm(due_at, said), _norm(remind_at, said)
    if kind == "reminder" and due_at and not remind_at:
        due_at, remind_at = None, due_at  # "remind me at 3" has a ping time, not a due date
    all_day = bool(due_at) and kind == "event" and len(str(due_at).strip()) == 10
    for value in (due_at, remind_at):
        db.parse(value)  # validate before saving or touching Google
    twin = store.find_duplicate(title, kind, db.fmt(_due(due_at, all_day)))
    if twin:
        return "Already saved (not added twice): " + store.describe(twin)
    tail = f" ({'; '.join(dropped)})" if dropped else ""
    if kind == "event" and due_at and gcal.healthy():
        try:
            eid = await asyncio.to_thread(gcal.create_event, title, str(due_at), recurrence, category, notes)
        except Exception as e:  # Google is unreachable or the authorization lapsed: keep the event anyway
            gcal.mark_down(e)
            print(f"[gcal] create failed, keeping the event locally: {e!r}")
        else:
            try:
                await gcal.sync()
            except Exception as e:  # created, but the read-back failed: mirror it by hand, never create it twice
                print(f"[gcal] sync after create failed: {e!r}")
            item = store.find_gcal(eid)
            if not item and recurrence == "none":
                item = store.add_item(title, kind, due_at, remind_at, recurrence, category, notes, all_day)
                store.set_gcal_id(item["id"], eid)
                item = store.get_item(item["id"])
            if item and remind_at:
                item = store.update_item(item["id"], remind_at=remind_at)
            if item:
                return "Saved to Google Calendar: " + store.describe(item) + tail
            return (f"Saved to Google Calendar: {title} ({due_at}), beyond the {config.GCAL_SYNC_DAYS}-day sync "
                    f"window." + tail)
    saved = store.describe(store.add_item(title, kind, due_at, remind_at, recurrence, category, notes, all_day))
    if kind == "event" and due_at and gcal.enabled():
        return ("Saved in the bot only for now (Google Calendar is disconnected; it uploads automatically once "
                f"reconnected): {saved}{tail}")
    if gcal.enabled():
        return f"Saved in the bot only (NOT on Google Calendar; only events sync): {saved}{tail}"
    return "Saved: " + saved + tail


def _due(due_at: str | None, all_day: bool):
    due = db.parse(due_at)
    return due.replace(hour=23, minute=59) if due and all_day else due


def _scope(ctx: ToolContext | None, category: str | None) -> tuple[str | None, str | None]:
    """(category, excluded category) for a query: an explicit category wins, otherwise the channel's area."""
    area = ctx.area if ctx and areas.split() else ""
    if category:
        return category, None
    return ("work", None) if area == "work" else (None, "work") if area == "personal" else (None, None)


@tool
def list_items(days_ahead: int = 7, category: Category = None,
               include_done: Annotated[bool, "Also show finished items."] = False, ctx: ToolContext = None) -> str:
    """List items: overdue, upcoming within days_ahead, and undated (open ones unless include_done)."""
    only, skip = _scope(ctx, category)
    items = store.list_items(int(days_ahead or 7), only, include_done=bool(include_done), exclude_category=skip)
    return "\n".join(store.describe(i) for i in items) or "Nothing found."


ItemRef = Annotated[str, "The item's id ('#12'), or words from its title ('the demo', 'go links', 'PRX-558')."]
_ITEM_ALIASES = {"id": "item", "itemid": "item", "ref": "item", "task": "item", "name": "item", "number": "item",
                 "due": "due_at", "date": "due_at", "when": "due_at", "time": "due_at", "newtime": "due_at",
                 "remind": "remind_at", "note": "notes", "status": "notes", "description": "notes",
                 "newtitle": "title", "repeat": "recurrence"}

# ---- "close 3", "tasks 14, 15 and 18 are done": which items the numbers in a message mean ----
_NUMBER = re.compile(r"(#?)(\d{1,5})(?![\w:/.%-])")
_NOT_ITEMS = {"ticket", "tickets", "pr", "prs", "issue", "issues", "job", "jobs", "in", "at", "for", "by", "until",
              "till", "on", "to", "around", "about", "of", "note", "fact", "memory", "version", "v", "port",
              "january", "february", "march", "april", "may", "june", "july", "august", "september", "october",
              "november", "december", "jan", "feb", "mar", "apr", "jun", "jul", "aug", "sep", "sept", "oct", "nov",
              "dec"}
_UNIT_AFTER = re.compile(r"\s*(?:am|pm|a\.m|p\.m|days?|hours?|hrs?|minutes?|mins?|weeks?|months?|years?|st|nd|rd|th|"
                         r"x|times|percent|%|dollars?|bucks|k|gb|mb)\b", re.I)
_ABOUT_ITEMS = re.compile(r"\b(?:close|complete|completed|done|finish|finished|delete|remove|cancel|mark|check|tick|"
                          r"update|move|push|bump|reschedule|postpone|rename|change|task|tasks|item|items|reminder|"
                          r"reminders|event|deadline|number|numbers|#\d)", re.I)


def _last_numbered(conversation: str) -> dict[int, int]:
    """{position: item id} for the numbered list in the assistant's last reply: what the user was looking at
    when they said "close 3"."""
    last = next((m for m in reversed(db.recent_messages(2, conversation, floor=False)) if m["role"] == "assistant"), None)
    if not last:
        return {}
    open_items = [dict(r) for r in store.conn.execute("SELECT id, title FROM items WHERE done=0 AND deleted_at IS NULL")]
    out = {}
    for line in last["content"].splitlines():
        m = re.match(r"\s*(?:[-*•]\s*)?\**(\d{1,2})[.)]\**\s+(.*)", line)
        if not m:
            continue
        pos, rest = int(m[1]), m[2]
        tag = re.search(r"#(\d+)", rest)
        if tag:
            out[pos] = int(tag[1])
            continue
        hits = [i for i in open_items if i["title"].lower() in rest.lower()]
        if hits:
            out[pos] = max(hits, key=lambda i: len(i["title"]))["id"]
    return out


def references(text: str, conversation: str, ctx: ToolContext | None = None) -> tuple[dict[int, dict], list[str]]:
    """({number: item}, notes for the model) for the bare numbers in a message that point at items.

    A number is an item id when that item is open and belongs in this channel; otherwise a position in the
    list the assistant last showed. When both readings hold, nothing is assumed: the model is told to ask."""
    if not text or not _ABOUT_ITEMS.search(text):
        return {}, []
    listed = _last_numbered(conversation)
    only, skip = _scope(ctx, None)
    visible = {i["id"] for i in store.list_items(3650, only, exclude_category=skip)}  # open, here, not a past event
    unclear: dict[int, tuple] = {}
    found, notes, prev_end, prev_ok = {}, [], -1, False
    for m in _NUMBER.finditer(text):
        before = text[:m.start()]
        if m.start() and re.search(r"[\w:/.$-]$", before[-1:]) and not m[1]:
            continue  # part of a word, a time, a date or a price
        if _UNIT_AFTER.match(text[m.end():]):
            prev_ok = False
            continue
        chained = prev_end >= 0 and re.fullmatch(r"[\s,&+]*(?:and|or)?[\s,&+]*", text[prev_end:m.start()] or "")
        word = (re.findall(r"[a-z.]+", before.lower()) or [""])[-1].rstrip(".")
        ok = prev_ok if chained else word not in _NOT_ITEMS
        prev_end, prev_ok = m.end(), ok
        if not ok:
            continue
        n = int(m[2])
        by_id = store.get_item(n)
        by_id = by_id if by_id and not by_id.get("deleted_at") and not by_id["done"] else None
        by_pos = store.get_item(listed[n]) if not m[1] and n in listed and listed[n] != n else None
        in_list = n in listed.values()
        if by_id and by_pos and not m[1] and not in_list and n not in visible:
            by_id = None  # an old or other-channel item that happens to have that id: the list position is meant
        if by_id and (m[1] or in_list or not by_pos):
            found[n] = by_id
        elif by_pos and not by_id:
            found[n] = by_pos
            notes.append(f"'{n}' means #{by_pos['id']} \"{by_pos['title']}\" (number {n} in the list you last showed).")
        elif by_pos and by_id:
            unclear[n] = (by_id, by_pos)
            notes.append(f"'{n}' is unclear: item #{by_id['id']} \"{by_id['title']}\" or number {n} in your last list "
                         f"(#{by_pos['id']} \"{by_pos['title']}\")? Don't change either: ask which one.")
        else:
            notes.append(f"There is no open item #{n}.")
    notes = [f"'{n}' means #{i['id']} \"{i['title']}\"." for n, i in found.items()
             if not any(x.startswith(f"'{n}' means") for x in notes)] + notes
    if ctx is not None:
        ctx.extra["item_unclear"] = unclear
    return found, notes


def _item(ref: str, ctx: ToolContext | None = None) -> dict:
    refs: dict[int, dict] = (ctx.extra.get("item_refs") if ctx else None) or {}
    m = re.fullmatch(r"\s*(\d+)\s*", str(ref))
    if m and int(m[1]) in refs:
        return refs[int(m[1])]  # the number the user typed, already resolved (an id or a list position)
    found = store.find_open(ref)
    if len(found) == 1:
        item = found[0]
        for n, (a, b) in ((ctx.extra.get("item_unclear") if ctx else None) or {}).items():
            if item["id"] in (a["id"], b["id"]) and not re.match(r"\s*#", str(ref)):
                raise LookupError(f"'{n}' could mean #{a['id']} \"{a['title']}\" or #{b['id']} \"{b['title']}\" "
                                  f"(number {n} in the last list). Nothing was changed: ask {config.owner()} which one.")
        wanted = {i["id"] for i in refs.values()}
        warned = ctx.extra.setdefault("ref_warned", set()) if ctx else set()
        if wanted and item["id"] not in wanted and item["id"] not in warned:
            warned.add(item["id"])  # once: a second, deliberate call for the same item goes through
            names = "; ".join(f"#{i['id']} \"{i['title']}\"" for i in refs.values())
            raise LookupError(f"'{ref}' is #{item['id']} \"{item['title']}\", but {config.owner()}'s message points at "
                              f"{names}. Call again with the right '#id' (or with '#{item['id']}' if you do mean it).")
        return item
    if found:
        raise LookupError(f"'{ref}' matches several items. Call again with the id of the right one:\n"
                          + "\n".join(store.describe(i) for i in found[:6]))
    done = store.find_done(ref)
    if done:
        raise LookupError(f"'{ref}' is already done: {store.describe(done)}. Nothing to change.")
    raise LookupError(f"no open item matches '{ref}'. Call list_items with days_ahead 60 to see them; "
                      f"if it was never saved, say so instead of claiming it's updated.")


def _synced(item: dict) -> bool:
    return bool(item.get("gcal_id") and gcal.enabled())


def _peek(ref, ctx) -> dict | None:
    """The item a reference means, for deciding whether to ask first (errors are left to the real call)."""
    try:
        refs = (ctx.extra.get("item_refs") if ctx else None) or {}
        m = re.fullmatch(r"\s*(\d+)\s*", str(ref))
        if m and int(m[1]) in refs:
            return refs[int(m[1])]
        found = store.find_open(ref)
        return found[0] if len(found) == 1 else None
    except Exception:  # noqa: BLE001
        return None


def _added_notes(item: dict, notes: str | None) -> str:
    """What `notes` adds to a synced event's description (models often resend the synced text plus their addition)."""
    notes, old = (notes or "").strip(), (item.get("notes") or "").strip()
    if old and notes.startswith(old):
        notes = notes[len(old):].lstrip(" |-—;,.\n")
    return notes


def _confirm_update(args: dict, ctx: ToolContext) -> str | None:
    """Moving an event that lives on Google Calendar, or adding to its description, changes it for everyone
    invited: ask first."""
    item = _peek(args.get("item"), ctx)
    if not item or not _synced(item):
        return None
    questions = []
    if args.get("due_at"):
        try:
            new = db.fmt(db.parse(args["due_at"]))
        except ValueError:
            return None  # the real call reports the bad time
        if new != item["due_at"]:
            questions.append(f"Move \"{item['title']}\" on Google Calendar from {db.pretty(item['due_at'])} to "
                             f"{db.pretty(new)}?")
    added = _added_notes(item, args.get("notes"))
    if added:
        questions.append(f"Add \"{added[:200]}\" to the description of \"{item['title']}\" on Google Calendar "
                         f"(guests see it too)?")
    return " ".join(questions) or None


def _wants_delete(said: str) -> bool:
    low = said.lower()
    closing = re.search(r"\b(close|closed|complete|completed|done|finish|finished|check(?:ed)? off|tick(?:ed)? off|"
                        r"resolve|resolved|wrapped up|knock(?:ed)? out)\b", low)
    deleting = re.search(r"\b(delete|remove|cancel|cancelled|canceled|scrap|trash|drop|get rid|erase|wipe|"
                         r"never ?mind|not happening|duplicate)\b", low)
    return bool(deleting) or not closing


def _confirm_delete(args: dict, ctx: ToolContext) -> str | None:
    """Deleting a synced event removes it from Google Calendar for good (and for its guests): ask first."""
    item = _peek(args.get("item"), ctx)
    if not item or not _synced(item) or not _wants_delete(_said(ctx) or "delete"):
        return None
    return f"Delete \"{item['title']}\" ({db.pretty(item['due_at'])}) from Google Calendar too? This can't be undone there."


@tool(writes=True, confirm=_confirm_update, aliases=_ITEM_ALIASES)
async def update_item(item: ItemRef, title: str = None, due_at: When = None, remind_at: RemindAt = None,
                      notes: str = None, recurrence: Recurrence = None, category: Category = None,
                      ctx: ToolContext = None) -> str:
    """Change fields of an existing item (e.g. a new time, or its latest status in notes)."""
    item = _item(item, ctx)
    id = item["id"]
    due_at, remind_at = _norm(due_at, _said(ctx)), _norm(remind_at, _said(ctx))
    fields = {k: v for k, v in dict(title=title, due_at=due_at, remind_at=remind_at, notes=notes,
                                    recurrence=recurrence, category=category).items() if v is not None}
    if not fields:
        return f"Error: nothing to change was given for #{id} {item['title']}. Pass the field(s) to update."
    for value in (due_at, remind_at):
        db.parse(value)
    tail = ""
    if _synced(item):
        fields.pop("recurrence", None)  # series rules are managed in Google Calendar
        # Google owns the description (meeting links, agendas): notes are added to its end, never replace it.
        added = _added_notes(item, fields.pop("notes", None))
        try:
            event = await asyncio.to_thread(gcal.patch_event, item["gcal_id"], fields.get("title"),
                                            fields.get("due_at"), added, fields.get("category"))
        except Exception as e:
            gcal.mark_down(e)
            return (f"Error: Google Calendar can't be reached ({e.__class__.__name__}), so \"{item['title']}\" was "
                    f"NOT changed. Tell {config.owner()} it needs reconnecting.")
        if added and event:
            fields["notes"] = gcal._normalize(event)["notes"]  # what Google has now, as the next sync reads it
        if notes is not None and not added:
            tail = " (notes unchanged: a Google Calendar description is only ever added to, never replaced)"
    return "Updated: " + store.describe(store.update_item(id, **fields)) + tail


@tool(writes=True, aliases=_ITEM_ALIASES)
def complete_item(item: ItemRef, ctx: ToolContext = None) -> str:
    """Mark an item done when the user says they finished or closed it (recurring items move to their next occurrence)."""
    return "Done: " + store.describe(store.complete_item(_item(item, ctx)["id"]))


@tool(writes=True, confirm=_confirm_delete, aliases=_ITEM_ALIASES)
async def delete_item(item: ItemRef, ctx: ToolContext = None) -> str:
    """Delete an item (for mistakes or cancelled plans; use complete_item for finished or closed work)."""
    item = _item(item, ctx)
    id = item["id"]
    said = _said(ctx)
    if said and not _wants_delete(said):
        # "close 33" is not "delete 33": finishing keeps it in the recap, deleting loses it.
        return "Done (closed, not deleted): " + store.describe(store.complete_item(id))
    if _synced(item):
        try:
            await asyncio.to_thread(gcal.delete_event, item["gcal_id"])
        except Exception as e:
            gcal.mark_down(e)
            return (f"Error: Google Calendar can't be reached ({e.__class__.__name__}), so \"{item['title']}\" was "
                    f"NOT deleted. Tell {config.owner()} it needs reconnecting.")
    store.delete_item(id)
    return f"Deleted #{id} {item['title']}" + (" (also from Google Calendar)." if _synced(item) else ".") + \
        f" (`!restore {id}` undoes this.)"


def restore_item(id: int) -> str:
    """Bring back a deleted item (the `!restore` command)."""
    item = store.get_item(int(id))
    if not item or not item.get("deleted_at"):
        return f"Error: #{id} isn't in the trash. Deleted items: " + \
            ("; ".join(f"#{i['id']} {i['title']}" for i in store.list_deleted()) or "none")
    return "Restored: " + store.describe(store.restore_item(int(id)))


@command("!trash", "recently deleted items (`!restore <id>` brings one back)")
def _trash_cmd(args: str, ctx) -> str:
    items = store.list_deleted()
    return "\n".join(f"🗑️ #{i['id']} [{i['kind']}/{i['category']}] {i['title']} — deleted {db.pretty(i['deleted_at'])}"
                     for i in items) or "The trash is empty."


@command("!restore", "restore a deleted item: `!restore <id>`")
def _restore_cmd(args: str, ctx) -> str:
    try:
        return restore_item(int(args.strip().lstrip("#")))
    except ValueError:
        return "Usage: `!restore <id>`"


@tool
def recap(days: Annotated[int, "How far back. 'This week' = days since Monday, plus 1."] = 7,
          category: Category = None, ctx: ToolContext = None) -> str:
    """What the user got done and what happened in the last N days: finished items, check-in answers and
    past events. Use for 'what did I do / accomplish this week?'."""
    n = db.now()
    days = max(1, int(days or 7))
    since = (n - timedelta(days=days - 1)).replace(hour=0, minute=0, second=0, microsecond=0)
    only, skip = _scope(ctx, category)
    keep = lambda i: (not only or i["category"] == only) and i["category"] != skip  # noqa: E731
    done = [i for i in store.done_since(since) if keep(i)]
    events = [i for i in store.events_between(since, n) if keep(i)]
    parts = [f"Recap from {since.strftime('%a %b %d')} to now ({n.strftime('%a %b %d %H:%M')}). "
             f"Only what's listed here happened; upcoming and open items are NOT accomplishments.",
             "Finished items:\n" + ("\n".join("  " + store.describe(i) for i in done) or "  (none recorded)"),
             "Events that already happened:\n" + ("\n".join("  " + store.describe(i) for i in events) or "  (none)")]
    checkins = skills.SKILLS.get("checkins")
    if checkins and only in (None, "work") and skip != "work":
        logs = checkins.history("work", days - 1)
        parts.append("Work check-in answers:\n"
                     + ("\n".join(f"  {r['date']}: {r['response']}" for r in logs) or "  (none)"))
    return "\n\n".join(parts)


# ---------- prompt context ----------
def context(ctx: ToolContext, query: str) -> str:
    n = db.now()
    # One date per line: small models misread weekdays from a run-on list.
    days = "\n".join(f"  {(n + timedelta(days=d)).strftime('%A %Y-%m-%d')}" + (" (today)" if d == 0 else "")
                     for d in range(14))
    only, skip = _scope(ctx, None)
    work_day = store.is_work_day(n) or only == "work"  # in the work channel, work is never hidden
    items = store.list_items(3, only, exclude_category=skip or (None if work_day else "work"))
    shown = items[:10]
    which = {"work": " work", None: ""}.get(only, "")
    note = "" if work_day or skip else ", work hidden"
    lines = [f"Calendar for resolving dates (\"next Friday\", \"every Monday\"):\n{days}",
             f"{config.owner().capitalize()}'s open{which} items (overdue + next 3 days{note})."
             f" None of these are done, and anything 'tomorrow' or 'in N days' hasn't happened yet:"]
    lines += ["  " + store.describe(i) for i in shown] or ["  (nothing)"]
    if len(items) > len(shown):
        lines.append(f"  (+{len(items) - len(shown)} more: use list_items)")
    if not work_day and not skip:
        lines.append("It's their day off: work items are hidden. Don't bring up work unless they ask; "
                     "if they do, use list_items with category 'work'.")
    if ctx.mode == "text" and query:
        refs, notes = references(query, ctx.conversation, ctx)
        ctx.extra["item_refs"] = refs
        if notes:
            lines.append("Numbers in their message: " + " ".join(notes))
        if _PRONOUN.search(query):
            recent = _recent_items(ctx.conversation)
            if recent:
                lines.append("Items just talked about, newest first (what \"that\", \"it\" or \"the last one\" "
                             "most likely means): " + "; ".join(f"#{i['id']} \"{i['title']}\"" for i in recent))
    if gcal.down_note():
        lines.append("Google Calendar is currently disconnected: new events are saved here only until it's back.")
    return "\n".join(lines)


_PRONOUN = re.compile(r"\b(that|it|this|them|those|these|the last one|the same|that one|this one)\b", re.I)


def _recent_items(conversation: str, limit: int = 3) -> list[dict]:
    """Items the last few replies created or changed, newest first."""
    out: list[dict] = []
    for m in reversed(db.recent_messages(6, conversation, with_tools=True)):
        for call in reversed(m.get("tools") or []):
            for num in re.findall(r"#(\d+)", str(call.get("result") or ""))[:2]:
                item = store.get_item(int(num))
                if item and not item.get("deleted_at") and all(o["id"] != item["id"] for o in out):
                    out.append(item)
    return out[:limit]


# ---------- shortcuts: messages that need no interpretation ----------
_NUMS = r"#?\d+(?:\s*(?:,|&|and|, and|\+)\s*#?\d+)*"
_WHAT = r"(?:(?:the|my|our)\s+)?(?:(?:work|personal|social)\s+)?(?:(?:tasks?|items?|reminders?|events?|deadlines?|numbers?|no\.?)\s*)?"
_DONE = r"(?:done|complete|completed|finished|closed)"
_CLOSE_CMD = re.compile(rf"(?:please\s+)?(?:close|complete|finish|check off|tick off|mark|done with)(?:\s+off)?\s+{_WHAT}"
                        rf"({_NUMS})(?:\s+(?:as\s+)?{_DONE})?(?:\s+please)?[\s.!]*", re.I)
_CLOSE_SAID = re.compile(rf"{_WHAT}({_NUMS})\s+(?:is|are|was|were)(?:\s+(?:all|both|now|already))*\s+{_DONE}[\s.!]*", re.I)
_LIST_CMD = re.compile(
    r"(?:please\s+)?(?:list|show|what(?:'s| is| are)|give me|see)(?:\s+me)?(?:\s+(?:all|of|my|the|our|open|current|"
    r"outstanding|remaining|on))*(?:\s+(work|personal|social))?(?:\s+(?:open|outstanding))?\s+"
    r"(tasks?|items?|todos?|to-dos?|to do list|list|reminders?|events?|deadlines?)(?:\s+(?:please|left|open|i have|"
    r"do i have|are open|are left))*[\s.?!]*", re.I)


_THAT_CMD = re.compile(
    r"(?:(?:actually|oops|sorry|wait|no|never ?mind|nvm|ok|okay|and|now|please)[\s,.!]+)*"
    r"(delete|remove|cancel|scrap|undo|close|complete|finish|check off)\s+"
    r"(?:that|it|this|that one|this one|the last one|that last one)(?:\s+(?:one|please|again))*[\s.!]*", re.I)
_DELEGATION = re.compile(r"\b(agent|agents|ticket|tickets|repo|repository|pr|prs|pull request|branch|worker|codebase|"
                         r"commit|merge|deploy)\b", re.I)
_PLANNER_ASK = re.compile(
    r"\W*(?:please\s+|can you\s+|could you\s+)?(?:remind me\b|"
    r"(?:delete|remove|cancel|move|reschedule|push|change|update)\b.{0,60}"
    r"\b(?:task|reminder|event|deadline|appointment|meeting)\b|(?:add|create|make|set|schedule|put|book|log)\b.{0,50}"
    r"\b(?:task|reminder|event|deadline|appointment|todo|to-do|meeting)\b|"
    r"what(?:'s| is| do i have)\s+(?:on\s+)?(?:my\s+)?(?:agenda|schedule|calendar|plate|todo list|to-do list)\b)", re.I)


def reroute(text: str, ctx: ToolContext) -> str | None:
    """A planner request typed where the planner isn't available (the agents channel) goes to the area that
    has it: work if they said so, otherwise personal."""
    if areas.allows(ctx.area, "planner") or not areas.split() or text.startswith("!"):
        return None
    if _DELEGATION.search(text) and not (_CLOSE_CMD.fullmatch(text) or _CLOSE_SAID.fullmatch(text)):
        return None  # that's about coding tickets, which live here
    planner_like = (_PLANNER_ASK.match(text) or _CLOSE_CMD.fullmatch(text) or _CLOSE_SAID.fullmatch(text)
                    or _LIST_CMD.fullmatch(text))
    if not planner_like:
        return None
    area = "work" if re.search(r"\b(work|job|office|standup|sprint)\b", text, re.I) else "personal"
    area = areas.resolve(area)
    return area if area != "main" and areas.allows(area, "planner") else None


def _record(ctx: ToolContext, name: str, args: dict, result: str) -> None:
    ctx.extra.setdefault("trace", []).append({"name": name, "arguments": args, "result": result[:240]})
    db.audit(f"tool:{name}", args, result, True, ctx.conversation, ctx.speaker or ctx.frontend)


def shortcut(text: str, ctx: ToolContext) -> str | None:
    """Answer "close 14, 15 and 18", "tasks 3 and 4 are done" or "list all tasks" directly.

    Only when the whole message is exactly that and every number is unmistakable; anything else (a title,
    an unclear number, a second request in the same message) is left to the model."""
    m = _CLOSE_CMD.fullmatch(text) or _CLOSE_SAID.fullmatch(text)
    if m:
        numbers = [int(n) for n in re.findall(r"\d+", m[1])]
        refs, _ = references(text, ctx.conversation, ctx)
        if ctx.extra.get("item_unclear") or any(n not in refs for n in numbers):
            return None  # the model gets the notes about what's unclear and asks
        lines = []
        for n in dict.fromkeys(numbers):
            result = "Done: " + store.describe(store.complete_item(refs[n]["id"]))
            _record(ctx, "complete_item", {"item": f"#{refs[n]['id']}"}, result)
            lines.append(result)
        head = "✅ Closed:" if len(lines) > 1 else "✅ Closed."
        return head + "\n" + "\n".join(f"-# ✔ {x}" for x in lines)
    m = _THAT_CMD.fullmatch(text)
    if m:
        last = next((x for x in reversed(db.recent_messages(2, ctx.conversation, with_tools=True))
                     if x["role"] == "assistant"), None)
        ids = {int(n) for c in (last or {}).get("tools") or [] if c.get("name") in ("add_item", "update_item", "complete_item")
               for n in re.findall(r"#(\d+)", str(c.get("result") or ""))[:1]}
        items = [i for i in map(store.get_item, ids) if i and not i.get("deleted_at")]
        if len(items) != 1 or items[0].get("gcal_id"):
            return None  # nothing, several, or a Google Calendar event (those ask first): the model sorts it out
        item, verb = items[0], m[1].lower()
        if verb in ("close", "complete", "finish", "check off"):
            result = "Done: " + store.describe(store.complete_item(item["id"]))
            _record(ctx, "complete_item", {"item": f"#{item['id']}"}, result)
            return f"✅ Closed.\n-# ✔ {result}"
        store.delete_item(item["id"])
        result = f"Deleted #{item['id']} {item['title']}. (`!restore {item['id']}` undoes this.)"
        _record(ctx, "delete_item", {"item": f"#{item['id']}"}, result)
        return f"🗑️ Removed \"{item['title']}\".\n-# ✔ {result}"
    m = _LIST_CMD.fullmatch(text)
    if m:
        category, noun = (m[1] or "").lower() or None, m[2].lower()
        only, skip = _scope(ctx, category)
        items = store.list_items(3650, only, exclude_category=skip)
        kind = next((k for k in ("reminder", "event", "deadline") if noun.startswith(k)), None)
        if kind:
            items = [i for i in items if i["kind"] == kind]
        _record(ctx, "list_items", {"days_ahead": 3650, **({"category": only} if only else {})},
                f"{len(items)} open item(s)")
        if not items:
            return "Nothing open. 🎉"
        label = f"{only} " if only else ""
        body = "\n".join(f"{n}. {store.describe(i)}" for n, i in enumerate(items[:40], 1))
        more = f"\n(+{len(items) - 40} more)" if len(items) > 40 else ""
        return (f"**Open {label}{kind + 's' if kind else 'items'} ({len(items)})**\n{body}{more}\n"
                f"-# Say e.g. \"close 2\" or \"close #{items[0]['id']}\", or `!trash` for deleted ones.")
    return None


# ---------- agenda / digest ----------
def agenda(days: int, include_work: bool | None = None, area: str = "") -> str:
    """Agenda text. Work items are hidden on non-work days unless include_work=True.

    area "work" shows only work items; "personal" leaves work out (it has its own channel)."""
    n = db.now()
    only = "work" if area == "work" else None
    if include_work is None:
        include_work = store.is_work_day(n)
    if area:
        include_work = area == "work"
    today_end = db.fmt(n.replace(hour=23, minute=59))
    overdue, today, later, undated = [], [], [], []
    hidden = 0 if include_work or area else len(store.list_items(days, category="work"))
    for it in store.list_items(days, only, exclude_category=None if include_work else "work"):
        if not it["due_at"]:
            undated.append(it)
        elif it["due_at"] < db.fmt(n) and it["kind"] != "event":  # events listed after their start are ongoing
            overdue.append(it)
        elif it["due_at"] <= today_end:
            today.append(it)
        else:
            later.append(it)
    title = {"work": " · 💼 work", "personal": " · 🏠 personal"}.get(area, "")
    parts = [f"📅 **{n.strftime('%A, %B %d')}**{title}"]
    for label, group in (("⚠️ Overdue", overdue), ("Today", today),
                         (f"Next {days} days", later), ("No date", undated)):
        if group:
            parts.append(f"**{label}**\n" + "\n".join("• " + store.describe(i) for i in group))
    if len(parts) == 1:
        parts.append("Nothing scheduled. 🎉")
    if hidden:
        parts.append(f"_💼 {hidden} work item(s) hidden for the weekend. `!agenda all` to see them._")
    if gcal.down_note() and area != "work":
        parts.append(gcal.down_note())
    return "\n\n".join(parts)


def _area(ctx, args: str = "") -> str:
    """The agenda area for a command: the channel's, unless `all` was asked for or it's the main channel."""
    area = getattr(ctx, "area", "") if areas.split() else ""
    return "" if args.lower() == "all" or area == "main" else area


@command("!agenda", "overdue + the next 3 days (`all` includes work on days off)")
def _agenda_cmd(args: str, ctx) -> str:
    return agenda(3, include_work=True if args.lower() == "all" else None, area=_area(ctx, args))


@command("!digest", "the morning digest, now")
def _digest_cmd(args: str, ctx) -> str:
    return agenda(3, area=_area(ctx))


@command("!week", "the next 7 days (`all` includes work on days off)")
def _week_cmd(args: str, ctx) -> str:
    return agenda(7, include_work=True if args.lower() == "all" else None, area=_area(ctx, args))


@command("!sync", "sync Google Calendar now")
async def _sync_cmd(args: str, ctx) -> str:
    if not gcal.enabled():
        return "Google Calendar isn't set up (see README)."
    try:
        n = await gcal.sync()
        return f"📆 Synced {n} events from Google Calendar.\n\n" + agenda(3, area=_area(ctx))
    except Exception as e:
        return gcal.down_note() or f"⚠️ Sync failed: {e}"


# ---------- background ----------
_last_sync = 0.0


def health() -> dict:
    open_items = store.conn.execute("SELECT COUNT(*) AS n FROM items WHERE done=0 AND deleted_at IS NULL").fetchone()["n"]
    if not config.GCAL_ENABLED:
        return {"ok": True, "open_items": open_items, "summary": f"{open_items} open items; Google Calendar off"}
    if not gcal.enabled():
        return {"ok": False, "open_items": open_items, "summary": "Google Calendar is on but was never authorized"}
    ok = gcal.STATE["ok"]
    return {"ok": ok, "open_items": open_items, "calendar": "connected" if ok else gcal.STATE["error"],
            "summary": f"{open_items} open items; Google Calendar " + (
                "connected" if ok else "DISCONNECTED: run `.venv/bin/python -m skills.planner.gcal` on the server"
                if gcal.STATE["auth"] else f"unreachable ({gcal.STATE['error'][:60]})")}


async def on_start():
    if config.GCAL_ENABLED and not gcal.enabled():
        print(f"[gcal] enabled but {config.GCAL_TOKEN} missing — run: .venv/bin/python -m skills.planner.gcal")


async def on_tick():
    global _last_sync
    # Sync first, so reminders and the digest see fresh events.
    if gcal.enabled() and time.monotonic() - _last_sync >= gcal.retry_minutes() * 60:
        _last_sync = time.monotonic()
        was_down = not gcal.STATE["ok"]
        try:
            n = await gcal.sync()
            if was_down:
                print(f"[gcal] reconnected; synced {n} events")
        except Exception as e:
            # Said once, then at a growing interval (up to hourly) instead of every few minutes.
            print(f"[gcal] sync failed (next try in {gcal.retry_minutes():.0f} min): {e!r}"[:400])

    store.roll_passed()  # recurring items move on first, so a reminder is for the occurrence that is current now
    for it in store.due_reminders():
        if it["category"] == "work" and not store.is_work_day():
            store.postpone_reminder(it, store.next_work_start())  # no work pings on days off
            continue
        when = f" at {db.pretty(it['due_at'])}" if it["due_at"] else ""
        await app.notify(f"⏰ **Reminder:** {it['title']}{when}" + (f"\n{it['notes']}" if it["notes"] else ""),
                         areas.for_category(it["category"]))
        store.mark_reminded(it)

    n = db.now()
    today = n.strftime("%Y-%m-%d")
    if n.time() >= db.time_of_day(config.DIGEST_TIME) and db.get_meta("last_digest") != today:
        db.set_meta("last_digest", today)
        await digest()


async def digest() -> None:
    """The morning digest: one message, or with a work channel set, a work one there and the rest in personal."""
    if not config.WORK_CHANNEL_ID:
        await app.notify("☀️ Good morning!\n" + agenda(3), areas.resolve("personal"))
        return
    await app.notify("☀️ Good morning!\n" + agenda(3, area="personal"), areas.resolve("personal"))
    if store.is_work_day() and store.list_items(3, category="work"):
        await app.notify("💼 Today at work:\n" + agenda(3, area="work"), "work")
