"""One real request through the full graph with the real Groq API (marker: groq).

Uses the main database's active dataset (read-only). Skipped when GROQ_API_KEY is not set.
"""
import datetime as dt

import pytest

from railmind.agent.graph import build_graph, run_turn
from railmind.agent.llm import GroqClient
from railmind.config import load_settings

pytestmark = pytest.mark.groq
PROMPT = ("A train from Peine is delayed by 30 minutes. Find a recovery strategy for passengers "
          "travelling to Wolfsburg. The train is the RE60 departing Peine at 07:23.")


def test_real_groq_end_to_end(tmp_path):
    s = load_settings()
    if s.groq_api_key is None or not s.groq_api_key.get_secret_value():
        pytest.skip("GROQ_API_KEY not set: real Groq smoke test not executed")
    key = s.groq_api_key.get_secret_value()
    llm = GroqClient(key, s.groq_model, s.groq_timeout_s)
    llm.check_model()
    ans = run_turn(build_graph(llm, s.database_url), llm, s.database_url, PROMPT, service_date=dt.date(2027, 1, 7),
                   secrets=[key], log_path=tmp_path / "runs.jsonl")
    print(ans["final_status"], ans["metrics"])
    assert ans["final_status"] in {"RECOMMENDED", "NEEDS_CLARIFICATION", "ESCALATED_HUMAN_REVIEW", "UNKNOWN"}
    assert ans["metrics"]["token_usage"]["total"] > 0
    if ans["final_status"] == "RECOMMENDED":
        assert ans["recommendation"]["verification"]["verdict"] == "PASS"
    assert key not in (tmp_path / "runs.jsonl").read_text(encoding="utf-8")
