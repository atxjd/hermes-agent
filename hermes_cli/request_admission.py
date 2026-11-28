"""Optional install-owned policy checks shared by model and board entry points."""

from __future__ import annotations

from collections.abc import Mapping
from contextlib import nullcontext
from functools import lru_cache
from importlib import import_module
import json
from pathlib import Path
from urllib.parse import urlsplit


class AdmissionDenied(BaseException):
    """Stop a refused attempt without triggering a provider retry."""

    def __init__(self, code="admission_unavailable"):
        super().__init__(code)
        self.code = code


class PolicyRefusedError(ValueError):
    """Structured board or tool policy refusal reported without an internal traceback."""

    is_policy_refusal = True

    def __init__(self, code: str, message: str = ""):
        super().__init__(message or code)
        self.code = code


@lru_cache(maxsize=1)
def backend():
    manifest = Path(__file__).with_name("admission_backend.json")
    try:
        raw = manifest.read_bytes()
    except FileNotFoundError:
        if manifest.is_symlink():
            raise AdmissionDenied() from None
        return None
    except OSError:
        raise AdmissionDenied() from None
    try:
        spec = json.loads(raw)
        module = spec["module"]
        if set(spec) != {"module"} or not all(part.isidentifier() for part in module.split(".")):
            raise ValueError
        policy = import_module(module)
        if not all(callable(getattr(policy, name, None)) for name in
                   ("check_admission", "check_managed_model_route", "board_read_only",
                    "goal_judge_model", "board_judge_scope")):
            raise TypeError
        return policy
    except Exception:
        raise AdmissionDenied() from None


def _origin(base_url):
    parts = urlsplit(str(base_url or ""))
    host = parts.hostname or ""
    if ":" in host:
        host = f"[{host}]"
    port = f":{parts.port}" if parts.port is not None else ""
    return f"{parts.scheme}://{host}{port}" if host else ""


def check_request(policy, request, *, purpose, model=None, provider=None,
                  api_mode=None, base_url=None, session_id=None):
    """Forward routing metadata, accounting for body overrides made by the SDK."""
    try:
        extra = request.get("extra_body")
        model = request.get("model", model)
        if isinstance(extra, Mapping):
            model = extra.get("model", model)
        result = policy.check_admission(
            purpose=purpose, model=model, provider=provider, api_mode=api_mode,
            base_url=_origin(base_url), session_id=session_id,
        )
        if result is not None:
            raise AdmissionDenied()
    except Exception:
        raise AdmissionDenied() from None


def admit_request(request, **route):
    policy = backend()
    if policy is not None:
        check_request(policy, request, **route)


def managed_model_routes_required():
    return backend() is not None


def check_managed_model_route(*, provider, base_url=None, **route):
    policy = backend()
    if policy is None:
        return provider
    try:
        value = policy.check_managed_model_route(provider=provider, base_url=_origin(base_url), **route)
        if not isinstance(value, str) or not value:
            raise AdmissionDenied()
        return value
    except Exception:
        raise AdmissionDenied() from None


def board_read_only(path):
    policy = backend()
    if policy is None:
        return False
    try:
        value = policy.board_read_only(path)
        if type(value) is not bool:
            raise AdmissionDenied()
        return value
    except Exception:
        raise AdmissionDenied() from None

def goal_judge_options():
    """An installation may select the model for a goal's current execution scope."""
    policy = backend()
    if policy is None:
        return {}
    try:
        model = policy.goal_judge_model()
        if model is None:
            return {}
        if not isinstance(model, str) or not model.strip():
            raise AdmissionDenied()
        return {"model": model}
    except Exception:
        raise AdmissionDenied() from None


def board_judge_scope(task_id, run_id=None, board_db=None):
    policy = backend()
    if policy is None:
        return nullcontext()
    try:
        return policy.board_judge_scope(task_id, run_id, board_db)
    except Exception:
        raise AdmissionDenied() from None


def record_turn_usage(*, session_id=None, model=None, provider=None, base_url=None,
                      prompt_tokens=0, completion_tokens=0, total_tokens=0):
    """Report completed API call token counts to an optional installation budget hook."""
    policy = backend()
    if policy is None:
        return
    hook = getattr(policy, "record_turn_usage", None)
    if not callable(hook):
        return
    try:
        verdict = hook(
            session_id=session_id,
            model=model,
            provider=provider,
            base_url=_origin(base_url),
            prompt_tokens=int(prompt_tokens or 0),
            completion_tokens=int(completion_tokens or 0),
            total_tokens=int(total_tokens or 0),
        )
    except AdmissionDenied:
        raise
    except Exception:
        raise AdmissionDenied() from None
    if isinstance(verdict, str) and verdict:
        raise AdmissionDenied(verdict)
    if verdict is not None:
        raise AdmissionDenied()


def check_kanban_mutation(operation: str, *, board_path=None, task_id=None, proposed=None):
    """Invoke an optional installation-owned Kanban mutation validator."""
    policy = backend()
    if policy is None:
        return
    hook = getattr(policy, "check_kanban_mutation", None)
    if not callable(hook):
        return
    verdict = hook(operation=operation, board_path=board_path, task_id=task_id, proposed=proposed)
    if isinstance(verdict, str) and verdict:
        raise PolicyRefusedError(verdict)
    if verdict is not None:
        raise PolicyRefusedError("kanban_policy_denied")
