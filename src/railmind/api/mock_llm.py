"""LLM client for API runs.

mock (default): OFFLINE and labelled. The real groq SDK on a mocked HTTP transport
(scripts/eval/mock_provider.MockProvider) driven by the scripted optimized-toolset policy
(scripts/eval/compare_architectures.IdealAgent), reused unchanged. Token usage in this mode is
scripted, not measured, and is reported as 0. No network, no key, no cost.
groq: the real provider (needs GROQ_API_KEY; never the default).
"""
from __future__ import annotations

import re
import sys

from railmind.config import PROJECT_ROOT

MOCK_KEY = "mock-offline-key"
_HHMM = re.compile(r"\b([0-3]?[0-9]|4[0-7]):([0-5][0-9])\b")


def _scripts():
    path = str(PROJECT_ROOT / "scripts" / "eval")
    if path not in sys.path:
        sys.path.insert(0, path)
    from compare_architectures import IdealAgent
    from mock_provider import MockProvider
    return IdealAgent, MockProvider


def make_llm(settings, event: dict, answer: str | None = None):
    from railmind.agent.llm import GroqClient
    if settings.llm_mode == "groq":
        return GroqClient(settings.groq_api_key, settings.groq_model, settings.groq_timeout_s)
    IdealAgent, MockProvider = _scripts()
    departure = event["departure_time"]
    if answer:                    # mock only: an HH:MM in the operator's clarification answer is the train
        m = _HHMM.search(answer)
        if m:
            departure = f"{int(m.group(1)):02d}:{m.group(2)}"
    policy = IdealAgent("optimized", {"origin": event["origin"], "departure_time": departure,
                                      "destination": event["destination"], "disruption_kind": event["kind"],
                                      "delay_min": event.get("delay_min")})

    def scripted(body: dict):     # the shared policy does not know the line; a time in the answer replaces it
        name, args = policy(body)
        if name == "resolve_disruption_context" and event.get("line") and departure == event["departure_time"]:
            args = {**args, "line": event["line"]}
        return name, args

    provider = MockProvider([scripted] * 20, api_key=MOCK_KEY)
    return GroqClient(MOCK_KEY, settings.groq_model, client=provider.sdk, sleep=lambda s: None)
