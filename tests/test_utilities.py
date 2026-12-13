"""Tests for the calculate tool: ordinary answers stay the same, and hostile expressions are refused fast.

    .venv/bin/python -m unittest tests.test_utilities
"""
import asyncio
import os
import sys
import tempfile
import time
import unittest

sys.stdout.reconfigure(encoding="utf-8", errors="replace")
_tmp = tempfile.mkdtemp()
os.environ.setdefault("DB_PATH", os.path.join(_tmp, "test.db"))
os.environ.update(GCAL_ENABLED="false", WEB_ENABLED="false", PERSONA_FILE=os.path.join(_tmp, "none.md"),
                  TIMEZONE="UTC", EMBED_MODEL="", LLM_CONTEXT="8192", OWNER_NAME="Sam")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core import skills  # noqa: E402
from core.tools import REGISTRY, ToolContext  # noqa: E402

skills.load()


def calculate(expression: str) -> str:
    return asyncio.run(REGISTRY.run("calculate", {"expression": expression}, ToolContext()))


class CalculateTest(unittest.TestCase):
    def test_ordinary_answers_are_unchanged(self):
        expected = {
            "(1250 * 0.15) / 12": "(1250 * 0.15) / 12 = 15.625",
            "sqrt(2) * pi": "sqrt(2) * pi = 4.442882938",
            "2**64": "2**64 = 18,446,744,073,709,551,616",
            "2^10": "2^10 = 1,024",
            "factorial(20)": "factorial(20) = 2,432,902,008,176,640,000",
            "1,250*0.15+max(2,3)": "1,250*0.15+max(2,3) = 190.5",
            "84.50 * 0.18": "84.50 * 0.18 = 15.21",
            "3200 - 1450 - 600 - 220": "3200 - 1450 - 600 - 220 = 930",
            "45 / 60 * 100": "45 / 60 * 100 = 75",
            "2**-10": "2**-10 = 0.0009765625",
            "round(2.675, 2)": "round(2.675, 2) = 2.67",
        }
        for expression, answer in expected.items():
            with self.subTest(expression=expression):
                self.assertEqual(calculate(expression), answer)

    def test_large_but_reasonable_numbers_still_work(self):
        self.assertTrue(calculate("999**999").startswith("999**999 = 368,063,488,259,223,"))
        self.assertTrue(calculate("factorial(1000)").startswith("factorial(1000) = 402,387,260,077,"))
        self.assertTrue(calculate("+".join(["1"] * 150)).endswith(" = 150"))

    def test_runaway_numbers_are_refused(self):
        for expression in ("factorial(10**7)", "factorial(5000)", "9**999**999", "(9**999)**999",
                           "2**1000**1000", "(2**1000)**1000", "*".join(["2**999"] * 20),
                           "1e300**1000", "10.5**1000", "exp(1000)", "sqrt(10**400)", "(10**400)/3",
                           "round(5, -10**7)"):
            with self.subTest(expression=expression):
                result = calculate(expression)
                self.assertTrue(result.startswith("Error: ValueError: "), result)

    def test_overlong_and_deep_expressions_are_refused(self):
        self.assertIn("too long", calculate("1" * 1001))
        self.assertIn("too deeply nested", calculate("-" * 900 + "1"))
        self.assertIn("too deeply nested", calculate("+".join(["1"] * 400)))

    def test_hostile_expression_returns_quickly(self):
        start = time.monotonic()
        for expression in ("factorial(10**7)", "factorial(99999)", "(9**999)**999**2", "round(1, -10**8)",
                           "*".join(["(2**999)"] * 100)):
            self.assertTrue(calculate(expression).startswith("Error"))
        self.assertLess(time.monotonic() - start, 1.0)


if __name__ == "__main__":
    unittest.main()
