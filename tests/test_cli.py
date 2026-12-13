"""The terminal front-end must start: a missing import in cli.py only shows up when main() runs."""
import asyncio
import contextlib
import io
import os
import sys
import tempfile
import unittest

_tmp = tempfile.mkdtemp()
os.environ.update(DB_PATH=os.path.join(_tmp, "test.db"), GCAL_ENABLED="false", WEB_ENABLED="false",
                  PERSONA_FILE=os.path.join(_tmp, "none.md"), TIMEZONE="UTC", EMBED_MODEL="",
                  LLM_CONTEXT="8192", OWNER_NAME="Sam")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import cli  # noqa: E402
from core import llm  # noqa: E402
from core.llm import Reply  # noqa: E402


class FakeLLM(llm.Provider):
    name = "fake"

    async def chat(self, messages, tools=None, **kw):
        return Reply("hello from the fake model")


class CliTest(unittest.TestCase):
    def test_one_message_starts_and_prints_the_reply(self):
        llm.set_provider(FakeLLM())
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            asyncio.run(cli.main(["hi"]))
        self.assertIn("[llm]", out.getvalue())
        self.assertIn("hello from the fake model", out.getvalue())


if __name__ == "__main__":
    unittest.main()
