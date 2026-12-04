"""The bridge between skills and whichever front-end is running (Discord, the terminal, ...).

Skills call `await app.notify("text", area="work")` to message the owner unprompted; the front-end
decides how (a post in that area's channel with an @mention, a DM, a printed line, ...). Optional
extras a front-end may support (ignored by the ones that don't):

    await app.notify(text, "main", thread=1234, mention=False, actions=[{"label": "Merge PR", ...}])
    thread_id = await app.thread("ticket-7 · my-repo", "first message", area="main")   # None if it can't
    error = await app.archive_thread(thread_id)                                          # None when archived
    app.health()                                                                         # front-end status
"""
import inspect
from typing import Awaitable, Callable


class App:
    def __init__(self):
        self.frontend = "none"
        self._notify: Callable[..., Awaitable[object]] | None = None
        self._thread: Callable[..., Awaitable[object]] | None = None
        self._health: Callable[[], dict] | None = None
        self._archive: Callable[[int], Awaitable[str | None]] | None = None

    def attach(self, frontend: str, notify: Callable[..., Awaitable[object]], thread=None, health=None,
               archive=None) -> None:
        self.frontend, self._notify, self._thread, self._health = frontend, notify, thread, health
        self._archive = archive

    async def notify(self, text: str, area: str = "main", **opts):
        """Send the owner a message in an area's channel (see core/areas.py). Returns a message id when there is one.

        opts: thread (a thread id to post in), mention (False = no @mention), actions (buttons)."""
        if self._notify is None:
            print(f"[notify:{area}] {text}")
            return None
        params = inspect.signature(self._notify).parameters
        if len(params) < 2:
            return await self._notify(text)  # a front-end without areas
        keyword = any(p.kind == p.VAR_KEYWORD for p in params.values())
        opts = {k: v for k, v in opts.items() if v is not None and (keyword or k in params)}
        return await self._notify(text, area, **opts)

    async def thread(self, name: str, text: str, area: str = "main") -> int | None:
        """Open a thread for one piece of work and return its id (None when the front-end has no threads)."""
        if self._thread is None:
            return None
        try:
            return await self._thread(name, text, area)
        except Exception as e:  # noqa: BLE001 - no thread is not a reason to fail the work
            print(f"[app] couldn't open a thread ({e.__class__.__name__}: {e}); using the channel instead")
            return None

    async def archive_thread(self, thread_id: int) -> str | None:
        """Archive (hide, not delete) a thread the assistant opened. None on success, else why not."""
        if self._archive is None:
            return "this front-end has no threads"
        try:
            return await self._archive(int(thread_id))
        except Exception as e:  # noqa: BLE001
            return f"{e.__class__.__name__}: {e}"

    def health(self) -> dict:
        try:
            return self._health() if self._health else {"frontend": self.frontend}
        except Exception as e:  # noqa: BLE001
            return {"frontend": self.frontend, "ok": False, "error": repr(e)}


app = App()
