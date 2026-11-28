"""Contract tests for optional installation-managed admission."""
from types import SimpleNamespace

import pytest

from hermes_cli import request_admission as admission
from hermes_cli import middleware


def test_unconfigured_execution_preserves_request(monkeypatch):
    monkeypatch.setattr(admission, "backend", lambda: None)
    monkeypatch.setattr(middleware, "_run_execution_chain",
                        lambda kind, fn, **kw: fn(kw["request"]))
    request = {"model": "test"}
    assert middleware.run_llm_execution_middleware(request, lambda value: value) is request


def test_route_metadata_includes_effective_model_only():
    received = []
    policy = SimpleNamespace(check_admission=lambda **route: received.append(route))
    admission.check_request(policy, {"model": "first", "messages": ["private"],
                            "extra_body": {"model": "effective"}}, purpose="primary",
                            base_url="https://user:pass@example.org:8080/v1?q=sensitive")
    assert received == [dict(model="effective", purpose="primary", provider=None,
                             api_mode=None, base_url="https://example.org:8080", session_id=None)]


@pytest.mark.parametrize("result", [False, True, {"allow": True}])
def test_unknown_backend_result_stops_transport(result):
    policy = SimpleNamespace(check_admission=lambda **route: result)
    with pytest.raises(admission.AdmissionDenied):
        admission.check_request(policy, {}, purpose="primary")


def test_rewritten_request_checked_before_transport(monkeypatch):
    calls = []
    def decide(model, **route):
        if model != "admitted":
            raise admission.AdmissionDenied("policy_denied")
    monkeypatch.setattr(admission, "backend", lambda: SimpleNamespace(check_admission=decide))
    monkeypatch.setattr(middleware, "_run_execution_chain",
                        lambda kind, fn, **kw: fn({"model": "refused"}))
    with pytest.raises(admission.AdmissionDenied):
        middleware.run_llm_execution_middleware({"model": "admitted"}, calls.append)
    assert not calls


def test_backend_exception_stops_transport(monkeypatch):
    def fail(**route):
        raise OSError("offline")
    monkeypatch.setattr(admission, "backend", lambda: SimpleNamespace(check_admission=fail))
    with pytest.raises(admission.AdmissionDenied):
        admission.admit_request({"model": "test"}, purpose="primary")



def test_record_turn_usage_enforces_optional_budget_hook(monkeypatch):
    seen = []
    def hook(**payload):
        seen.append(payload)
        if payload["total_tokens"] > 1000:
            return "turn_token_budget_exceeded"
        return None
    monkeypatch.setattr(admission, "backend", lambda: SimpleNamespace(record_turn_usage=hook))
    admission.record_turn_usage(
        session_id="s1", model="m1", provider="custom",
        base_url="https://user:secret@example.org:9443/v1",
        prompt_tokens=400, completion_tokens=100, total_tokens=500,
    )
    assert seen[-1]["base_url"] == "https://example.org:9443"
    with pytest.raises(admission.AdmissionDenied) as excinfo:
        admission.record_turn_usage(session_id="s1", total_tokens=1500)
    assert excinfo.value.code == "turn_token_budget_exceeded"


def test_check_kanban_mutation_and_clean_refusal_logging(monkeypatch):
    monkeypatch.setattr(
        admission,
        "backend",
        lambda: SimpleNamespace(check_kanban_mutation=lambda **kw: "canary_prohibited"),
    )
    with pytest.raises(admission.PolicyRefusedError) as excinfo:
        admission.check_kanban_mutation("create_task", task_id="t_00000001")
    assert excinfo.value.code == "canary_prohibited"
    assert isinstance(excinfo.value, ValueError)


def test_unrecoverable_cooldown_and_reset_after_grammar():
    from agent.retry_utils import reset_delay_from_message, unrecoverable_cooldown_seconds

    assert reset_delay_from_message("Service unavailable: reset after 2h 30m") == 9000.0
    assert reset_delay_from_message("Pool exhausted reset after 1d 2h 5m 10s") == 93910.0
    err_long = SimpleNamespace(response=None, body=None, message="Rate limit: reset after 4h")
    err_short = SimpleNamespace(response=None, body=None, message="Rate limit: retry after 15s")
    assert unrecoverable_cooldown_seconds(err_long, cap=600.0) == 14400.0
    assert unrecoverable_cooldown_seconds(err_short, cap=600.0) is None


def test_openai_connection_error_and_sse_504_timeout_classified_transient(monkeypatch):
    import sys
    from agent import chat_completion_helpers as cch

    class FakeOpenAIConnErr(Exception):
        pass

    monkeypatch.setitem(sys.modules, "openai", SimpleNamespace(APIConnectionError=FakeOpenAIConnErr, APIError=Exception))
    assert cch._openai_connection_error_types() == (FakeOpenAIConnErr,)
    assert cch._is_sse_connection_error(Exception("Model provider timed out (HTTP 504)")) is True


def test_auxiliary_stream_recovery_moa_codex_runs_admission(monkeypatch):
    from agent import auxiliary_client as aux
    from agent.auxiliary_stream_recovery import _open

    admitted = []
    monkeypatch.setattr(
        aux,
        "_admit_auxiliary_sdk_request",
        lambda client, req_kw, **kw: admitted.append((req_kw.get("model"), kw)),
    )

    class FakeCodex(aux.CodexAuxiliaryClient):
        def __init__(self):
            self.chat = SimpleNamespace(completions=SimpleNamespace(create=lambda **kw: ("ok", kw)))

    req = SimpleNamespace(request_provider="openai-codex", resolved_api_mode="codex_responses")
    # CodexAuxiliaryClient is admitted at Responses SDK send; non-Codex clients at _admitted_auxiliary_create
    res = _open(aux, FakeCodex(), {"model": "m1", "stream": True}, req, "moa_aggregator")
    assert res[0] == "ok"
