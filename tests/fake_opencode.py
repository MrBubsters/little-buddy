#!/usr/bin/env python3
"""Stand-in for the `opencode` CLI in tests: emits the JSON events `opencode run --format json` prints.

FAKE_OPENCODE picks the scenario: ok (default) | auth | denied | expensive | big | review.
FAKE_OPENCODE_LOG, if set, gets one JSON line per invocation with argv, cwd and the stdin prompt.
"""
import json
import os
import sys
import time

prompt = sys.stdin.read()
if os.environ.get("FAKE_OPENCODE_LOG"):
    with open(os.environ["FAKE_OPENCODE_LOG"], "a", encoding="utf-8") as f:
        f.write(json.dumps({"argv": sys.argv[1:], "cwd": os.getcwd(), "prompt": prompt}) + "\n")

scenario = os.environ.get("FAKE_OPENCODE", "ok")
sid = "ses_" + ("resumed" if "--session" in sys.argv else scenario)
msg = "msg_1"


def emit(d):
    print(json.dumps(d), flush=True)


def step_finish(cost):
    emit({"type": "step_finish", "sessionID": sid, "part": {"type": "step-finish", "messageID": msg, "reason": "stop",
          "tokens": {"total": 2000, "input": 1800, "output": 200}, "cost": cost}})


if scenario == "auth":
    emit({"type": "error", "sessionID": sid, "error": {"name": "APIError", "data": {"message": "401 Incorrect API key provided"}}})
    sys.exit(1)
if scenario == "transient":
    emit({"type": "error", "sessionID": sid, "error": {"name": "APIError", "data": {"message": "fetch failed: ECONNRESET"}}})
    sys.exit(1)
if scenario == "credits":
    emit({"type": "error", "sessionID": sid, "error": {"name": "APIError", "data": {
          "message": "You have no credits remaining. Add credits to continue using the API."}}})
    sys.exit(1)
emit({"type": "step_start", "sessionID": sid, "part": {"type": "step-start", "messageID": msg}})
emit({"type": "tool_use", "sessionID": sid, "part": {"type": "tool", "tool": "bash", "messageID": msg,
      "state": {"status": "completed", "input": {"command": "npm test"}}}})
if scenario == "big":  # a tool event far beyond asyncio's default 64 KiB line limit
    emit({"type": "tool_use", "sessionID": sid, "part": {"type": "tool", "tool": "write", "messageID": msg,
          "state": {"status": "completed", "input": {"filePath": "data/big.json", "content": "x" * (300 * 1024)}}}})
    scenario = "ok"
if scenario == "denied":
    emit({"type": "tool_use", "sessionID": sid, "part": {"type": "tool", "tool": "bash", "messageID": msg,
          "state": {"status": "error", "input": {"command": "gh pr merge 7"},
                    "error": "The user has specified a rule which prevents you from using this specific tool call."}}})
step_finish(0.01)
if scenario == "expensive":
    step_finish(9.99)
    time.sleep(30)
if scenario == "exit1":
    print("level=ERROR message=\"stream error\" error=\"Rate limit reached for gpt-6-luna on tokens per min\"", file=sys.stderr)
    emit({"type": "text", "sessionID": sid, "part": {"type": "text", "messageID": msg, "text": "README updated and PR opened."}})
    step_finish(0.02)
    sys.exit(1)
if scenario == "review_inline":
    emit({"type": "text", "sessionID": sid, "part": {"type": "text", "messageID": msg, "text": (
          "Verdict: changes requested\n\nThe fix is close, but two things need work.\n\n```json\n"
          '{"comments": [{"path": "src/nav.ts", "line": 3, "body": "Water tiles are never marked blocked."},\n'
          '              {"path": "./docs/nav.md", "line": 40, "body": "This page still says walls are ignored."}]}\n'
          "```")}})
    step_finish(0.03)
    sys.exit(0)
if scenario == "review_blocking":  # labelled findings, the minor one written first
    emit({"type": "text", "sessionID": sid, "part": {"type": "text", "messageID": msg, "text": (
          "Verdict: changes requested\n\nOne thing has to change.\n\n```json\n"
          '{"comments": [{"path": "src/nav.ts", "line": 3, "severity": "minor", "body": "Name the constant."},\n'
          '              {"path": "src/nav.ts", "line": 4, "severity": "Blocking", "body": "Water is walkable."}]}\n'
          "```")}})
    step_finish(0.03)
    sys.exit(0)
if scenario == "review_minor":  # nothing blocking: approved, with notes
    emit({"type": "text", "sessionID": sid, "part": {"type": "text", "messageID": msg, "text": (
          "Verdict: approve\n\nIt does what was asked.\n\n- **Minor:** the README still names the old flag.\n\n"
          '```json\n{"comments": [{"path": "src/nav.ts", "line": 3, "severity": "minor", "body": "Name the constant."}]}\n'
          "```")}})
    step_finish(0.03)
    sys.exit(0)
if scenario == "review":
    emit({"type": "text", "sessionID": sid, "part": {"type": "text", "messageID": msg,
          "text": "Verdict: changes requested\n\n1. `nav.py:12`: water tiles are never marked blocked."}})
    step_finish(0.03)
    sys.exit(0)
emit({"type": "text", "sessionID": sid, "part": {"type": "text", "messageID": msg,
      "text": "Docs updated and pushed; opened https://github.com/MrBubsters/demo/pull/8."}})
step_finish(0.02)
