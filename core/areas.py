"""Areas: the assistant split across channels so each keeps a small prompt.

    main      CHANNEL_ID (or DMs): agents, general chat, anything else
    work      WORK_CHANNEL_ID: work items, the work check-in
    personal  PERSONAL_CHANNEL_ID: personal and social items, the morning digest

Each area has its own chat history (its conversation id is the area name) and only sees the
skills it needs (AREA_SKILLS_OFF), so tool schemas, guides and live context for the others
stay out of its prompt. An area whose channel isn't set falls back to main, which then keeps
those skills, so a single-channel setup works exactly as before.
"""
import config

AREAS = ("main", "work", "personal")


def channel(area: str) -> int:
    """The Discord channel id for an area (0 = none set: main falls back to DMs)."""
    return {"work": config.WORK_CHANNEL_ID, "personal": config.PERSONAL_CHANNEL_ID}.get(area, config.CHANNEL_ID)


def resolve(area: str | None) -> str:
    """The area that actually handles `area`: itself if its channel is set, otherwise main."""
    return area if area in ("work", "personal") and channel(area) else "main"


def split() -> bool:
    """True when at least one area channel is set up."""
    return bool(config.WORK_CHANNEL_ID or config.PERSONAL_CHANNEL_ID)


def for_channel(channel_id: int | None) -> str | None:
    """The area a channel belongs to, or None if the bot doesn't listen there."""
    if not channel_id:
        return None
    for a in ("work", "personal"):
        if channel(a) == channel_id:
            return a
    return "main" if channel_id == config.CHANNEL_ID else None


def for_category(category: str | None) -> str:
    """Where a planner item's notifications go."""
    return resolve("work" if category == "work" else "personal")


def allows(area: str, skill: str) -> bool:
    """Whether a skill is available in an area ('' = no area: everything, e.g. the terminal)."""
    return not area or skill not in config.AREA_SKILLS_OFF.get(area, ())


NOTES = {
    "work": "This is {owner}'s WORK channel. Everything here is about their job: new items default to category "
            "'work', and the plans shown are work items. Personal plans live in their personal channel.",
    "personal": "This is {owner}'s PERSONAL channel: their own life, friends, family and errands. Work items are "
                "kept in their work channel and aren't shown here; don't bring work up unless they do.",
    "main": "This is {owner}'s main channel, for coding agents and general questions. Plans, tasks and reminders "
            "are kept in their work and personal channels: if they ask for one here, say which channel handles it.",
}


def note(area: str) -> str:
    """A line for the system prompt saying which channel this is (empty when not split)."""
    if not area or not split():
        return ""
    if area == "main" and allows("main", "planner"):
        return ""  # main still handles plans (only one area channel set)
    return NOTES[area].replace("{owner}", config.owner())
