"""The bridge between skills and whichever front-end is running (Discord, the terminal, ...).

Skills call `await app.notify("text", area="work")` to message the owner unprompted; the front-end
decides how (a post in that area's channel with an @mention, a DM, a printed line, ...).
"""
import inspect
from typing import Awaitable, Callable


class App:
    def __init__(self):
        self.frontend = "none"
        self._notify: Callable[[str], Awaitable[object]] | None = None

    def attach(self, frontend: str, notify: Callable[[str], Awaitable[object]]) -> None:
        self.frontend, self._notify = frontend, notify

    async def notify(self, text: str, area: str = "main"):
        """Send the owner a message in an area's channel (see core/areas.py). Returns a message id when there is one."""
        if self._notify is None:
            print(f"[notify:{area}] {text}")
            return None
        if len(inspect.signature(self._notify).parameters) < 2:
            return await self._notify(text)  # a front-end without areas
        return await self._notify(text, area)


app = App()
