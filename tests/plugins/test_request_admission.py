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
