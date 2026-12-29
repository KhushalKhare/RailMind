"""BUG-017: a result may only be RECOMMENDED (and approved) if it answers the submitted event.

A scripted agent (offline; real groq SDK on a mock transport) declares something else than the event asked for.
"""
from __future__ import annotations

import pytest

from api_support import H, client, corridor_url, event, wait_ready, wait_run  # noqa: F401

pytestmark = pytest.mark.integration
REQUEST_CHECKS = {"request_kind", "request_delay", "request_origin", "request_destination", "request_train"}
RIGHT = {"origin": "Peine", "departure_from": "07:23", "destination": "Wolfsburg", "kind": "delay", "delay_min": 30}


class Agent:
    """resolve -> simulate -> submit the best strategy; after a failed verification it starts again with the
    next context, or submits the same thing again when it has none."""

    def __init__(self, *contexts: dict):
        self.contexts, self.step, self.feedback, self.submission = list(contexts), 0, [], None

    def __call__(self, body):
        from mock_provider import last_tool

        last = body["messages"][-1]
        if last["role"] == "user" and last["content"].startswith("Verification FAILED"):
            self.feedback.append(last["content"])
            if len(self.contexts) == 1:
                return self.submission
            self.contexts.pop(0)
            self.step = 0
        self.step += 1
        if self.step == 1:
            return ("resolve_disruption_context", self.contexts[0])
        if self.step == 2:
            assert last_tool(body)["status"] == "OK", last_tool(body)
            return ("simulate_recovery_strategies", {})
        r = last_tool(body)
        self.submission = ("submit_recommendation", {"strategy": r["data"]["ranking"][0], "rationale": "Best ranked.",
                                                     "simulation_result_id": r["result_id"]})
        return self.submission


@pytest.fixture(scope="module")
def api(corridor_url, tmp_path_factory):
    with client(corridor_url, tmp_path_factory.mktemp("api")) as c:
        wait_ready(c)
        yield c


def use(monkeypatch, *agents):
    """The n-th execution uses the n-th agent."""
    from railmind.agent.llm import GroqClient
    from railmind.api import mock_llm

    _, MockProvider = mock_llm._scripts()
    left = list(agents)

    def make_llm(settings, ev, answer=None):
        prov = MockProvider([left.pop(0)] * 20)
        return GroqClient("mock-offline-key", settings.groq_model, client=prov.sdk, sleep=lambda s: None)

    monkeypatch.setattr(mock_llm, "make_llm", make_llm)


def submit(api, **over):
    d = api.post("/api/v1/disruptions", headers=H, json=event(**over)).json()
    return finish(api, d["run_id"])


def finish(api, run_id):
    run = wait_run(api, run_id)
    return run, api.get(f"/api/v1/runs/{run_id}/result", headers=H).json()


def approve(api, run):
    return api.post(f"/api/v1/runs/{run['id']}/approve", headers=H, json={"operator": "op"}).status_code


@pytest.mark.parametrize("wrong, check", [
    ({"delay_min": 5}, "request_delay"),
    ({"destination": "Braunschweig Hbf"}, "request_destination"),
    ({"kind": "cancellation", "delay_min": None}, "request_kind"),
    ({"departure_from": "08:23"}, "request_train"),
    ({"origin": "Lehrte", "departure_from": "07:06", "line": "RE60"}, "request_origin"),
], ids=["delay", "destination", "kind", "train", "origin"])
def test_plan_for_another_disruption_is_never_recommended_or_approvable(api, monkeypatch, wrong, check):
    agent = Agent({k: v for k, v in (RIGHT | wrong).items() if v is not None})
    use(monkeypatch, agent)
    run, res = submit(api)
    assert run["final_status"] == "ESCALATED_HUMAN_REVIEW", run
    assert res["recommendation"] is None and res["verification"]["verdict"] == "FAIL"
    assert check in {c["check"] for c in res["verification"]["checks"] if c["verdict"] == "FAIL"}
    assert check in agent.feedback[0]                       # the agent was told what is wrong
    assert approve(api, run) == 409


def test_agent_can_correct_itself_after_the_mismatch(api, monkeypatch):
    use(monkeypatch, Agent(RIGHT | {"delay_min": 5}, RIGHT))
    run, res = submit(api)
    assert run["final_status"] == "RECOMMENDED", run
    assert res["disruption"]["delay_min"] == 30
    assert approve(api, run) == 201


def test_unknown_line_is_never_recommended(api):
    """The shipped mock mode used to drop the line and answer for RE60."""
    run, res = submit(api, line="ICE999")
    assert run["final_status"] == "NEEDS_CLARIFICATION", run
    assert res["recommendation"] is None and approve(api, run) == 409


def test_wrong_line_is_caught_even_if_the_agent_ignores_it(api, monkeypatch):
    use(monkeypatch, Agent(RIGHT))
    run, res = submit(api, line="ICE999")
    assert run["final_status"] == "ESCALATED_HUMAN_REVIEW", run
    assert "request_train" in {c["check"] for c in res["verification"]["checks"] if c["verdict"] == "FAIL"}


def test_matching_event_passes_all_request_checks(api):
    run, res = submit(api)
    assert run["final_status"] == "RECOMMENDED"
    assert REQUEST_CHECKS <= {c["check"] for c in res["verification"]["checks"] if c["verdict"] == "PASS"}


@pytest.mark.parametrize("answer, status", [
    ("The 07:23 train.", "RECOMMENDED"), ("The RE60.", "RECOMMENDED"), ("The later one.", "ESCALATED_HUMAN_REVIEW")])
def test_clarified_train_must_be_named_by_the_operator(api, monkeypatch, answer, status):
    run, _ = submit(api, departure_time="07:24", line=None)
    assert run["final_status"] == "NEEDS_CLARIFICATION"
    use(monkeypatch, Agent(RIGHT))
    assert api.post(f"/api/v1/runs/{run['id']}/resume", headers=H, json={"answer": answer}).status_code == 202
    run, _ = finish(api, run["id"])
    assert run["final_status"] == status, run


def test_clarification_cannot_change_the_delay(api, monkeypatch):
    run, _ = submit(api, departure_time="07:24")
    use(monkeypatch, Agent(RIGHT | {"delay_min": 5}))
    api.post(f"/api/v1/runs/{run['id']}/resume", headers=H, json={"answer": "The 07:23 train."})
    run, _ = finish(api, run["id"])
    assert run["final_status"] == "ESCALATED_HUMAN_REVIEW", run
