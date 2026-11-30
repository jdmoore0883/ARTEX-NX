#!/usr/bin/env python3
"""Stub reasoner for the tests (used via ARTEXNX_LLM_CMD). Reads the prompt on
stdin and prints a JSON decision. STUB_PLANNER picks the planner's behaviour:
  dispatch (default) - always dispatch one intent (keeps spending turns)
  prove              - prove the goal straight away
  idle               - no actions (lets the planner-round limit end the task)
Workers answer `done`; with STUB_WORKER_ACTIONS (a JSON list of actions) they
return those actions first, plus `done`."""

import json
import os
import sys

prompt = sys.stdin.read()
if "PLANNER agent" in prompt:
    mode = os.environ.get("STUB_PLANNER", "dispatch")
    if mode == "prove":
        acts = [{"type": "prove_goal", "rationale": "stub"}]
    elif mode == "idle":
        acts = []
    else:
        acts = [{"type": "dispatch_intent", "summary": "stub intent", "detail": ""}]
    print(json.dumps({"thought": "stub", "actions": acts}))
else:
    acts = json.loads(os.environ.get("STUB_WORKER_ACTIONS", "[]"))
    print(json.dumps({"thought": "stub", "actions": [*acts, {"type": "done"}]}))
