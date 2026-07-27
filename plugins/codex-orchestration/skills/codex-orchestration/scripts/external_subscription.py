"""Sealed dispatch for audited first-party subscription model adapters."""

from __future__ import annotations

import importlib.util
import sys
from collections.abc import Callable
from pathlib import Path
from types import ModuleType
from typing import Any

import external_providers
import fable_advisor_mcp

FABLE_PROVIDER = "claude-fable"
FABLE_MODEL = "claude-fable-5"
OPUS_PROVIDER = "claude-opus"
OPUS_MODEL = "claude-opus-5"
KIMI_PROVIDER = "kimi-code"
KIMI_MODEL = "k3"
SEALED_MODELS = {
    FABLE_PROVIDER: FABLE_MODEL,
    OPUS_PROVIDER: OPUS_MODEL,
    KIMI_PROVIDER: KIMI_MODEL,
}
OPERATION_SEATS = {
    "create_plan": "planner",
    "revise_plan": "planner",
    "review_plan": "advisor",
    "design_handoff": "designer",
}


class SubscriptionAdapterError(RuntimeError):
    """A subscription route is unavailable or outside its sealed contract."""


def _require(condition: bool, detail: str) -> None:
    if not condition:
        raise SubscriptionAdapterError(detail)


def _load_kimi_adapter() -> ModuleType:
    """Load the Linux-only Kimi adapter only after its route is selected."""

    scripts_dir = Path(__file__).resolve(strict=True).parent
    candidate = scripts_dir / "kimi_code_designer.py"
    try:
        resolved = candidate.resolve(strict=True)
        _require(
            resolved == candidate and candidate.is_file(),
            "the sealed Kimi Code adapter path is unsafe",
        )
        module_name = f"{__name__}._sealed_kimi_code_designer"
        spec = importlib.util.spec_from_file_location(module_name, candidate)
        _require(
            spec is not None
            and spec.loader is not None
            and spec.origin is not None
            and Path(spec.origin).resolve(strict=True) == candidate,
            "the sealed Kimi Code adapter origin is invalid",
        )
        module = importlib.util.module_from_spec(spec)
        previous = sys.modules.get(module_name)
        sys.modules[module_name] = module
        try:
            spec.loader.exec_module(module)
        except BaseException:
            if previous is None:
                sys.modules.pop(module_name, None)
            else:
                sys.modules[module_name] = previous
            raise
        _require(
            Path(module.__file__).resolve(strict=True) == candidate,
            "the sealed Kimi Code adapter origin changed during load",
        )
        return module
    except (ImportError, OSError, SubscriptionAdapterError) as exc:
        raise SubscriptionAdapterError(
            "the sealed Kimi Code adapter is unavailable on this host"
        ) from exc


def validate_route(
    provider_id: str,
    model: str,
    effort: str,
    operation: str,
) -> tuple[dict[str, Any], str]:
    """Resolve only manifest-sealed provider/model/effort/operation tuples."""

    _require(provider_id in SEALED_MODELS, "subscription provider is not audited")
    provider = external_providers.load_provider(provider_id)
    _require(
        provider["lane"] == "subscription", "provider is not a subscription adapter"
    )
    _require(
        model == SEALED_MODELS[provider_id],
        "subscription provider/model pair is not sealed",
    )
    selected_effort = external_providers.resolve_effort(provider, model, effort)
    adapter = provider["subscription_adapter"]
    _require(
        operation in adapter["allowed_operations"],
        "subscription operation is not allowed",
    )
    _require(
        OPERATION_SEATS.get(operation) in adapter["allowed_seats"],
        "subscription seat is not allowed",
    )
    return provider, selected_effort


def status(
    *,
    provider_id: str = FABLE_PROVIDER,
    model: str = FABLE_MODEL,
    effort: str = "high",
    seat: str = "planner",
) -> dict[str, Any]:
    """Check route and first-party login without making a model call."""

    _require(
        seat in {"planner", "advisor", "designer"},
        "subscription seat is unsupported",
    )
    operation = {
        "planner": "create_plan",
        "advisor": "review_plan",
        "designer": "design_handoff",
    }[seat]
    provider, selected_effort = validate_route(provider_id, model, effort, operation)
    if provider["subscription_adapter"]["module"] == "kimi_code_designer":
        result = _load_kimi_adapter().status()
        _require(result.get("model") == model, "configured Kimi route model drifted")
        _require(
            result.get("effort") == selected_effort,
            "configured Kimi effort differs from the requested effort",
        )
        return result
    route = fable_advisor_mcp.load_fable_route(seat=seat)
    _require(route["model"] == model, "configured Claude route model drifted")
    _require(
        route["effort"] == selected_effort,
        "configured Claude effort differs from the requested effort",
    )
    executable = fable_advisor_mcp.resolve_claude()
    auth = fable_advisor_mcp.check_claude_auth(executable)
    return {
        "provider": provider_id,
        "model": model,
        "effort": selected_effort,
        "seat": seat,
        "auth": auth["auth_method"],
        "runtime_identity": provider["runtime_identity"],
        "model_call": False,
    }


def invoke(
    operation: str,
    arguments: dict[str, str],
    *,
    provider_id: str = FABLE_PROVIDER,
    model: str = FABLE_MODEL,
    effort: str = "high",
) -> dict[str, Any]:
    """Dispatch one operation through the existing no-tools Claude bridge."""

    _, selected_effort = validate_route(provider_id, model, effort, operation)
    expected_keys = {
        "create_plan": {"packet"},
        "revise_plan": {"task", "current_plan", "critique", "history"},
        "review_plan": {"packet"},
        "design_handoff": {"packet"},
    }
    _require(
        type(arguments) is dict and set(arguments) == expected_keys[operation],
        "subscription arguments are invalid",
    )
    _require(
        all(type(value) is str and bool(value.strip()) for value in arguments.values()),
        "subscription arguments must be non-empty strings",
    )
    if provider_id == KIMI_PROVIDER:
        result = _load_kimi_adapter().invoke(arguments["packet"])
        _require(result.get("model") == model, "subscription request model drifted")
        _require(
            result.get("effort") == selected_effort,
            "subscription request effort drifted",
        )
        _require(
            result.get("runtime_identity") == "request_route_attestation"
            and result.get("runtime_model_confirmed") is False,
            "subscription request-route attestation is invalid",
        )
        _require(
            isinstance(result.get("design_handoff"), str)
            and bool(result["design_handoff"].strip()),
            "subscription design handoff is invalid",
        )
        return result
    seat = OPERATION_SEATS[operation]
    configured = fable_advisor_mcp.load_fable_route(seat=seat)
    _require(
        configured["model"] == model,
        "configured Claude route model differs from the requested model",
    )
    _require(
        configured["effort"] == selected_effort,
        "configured Claude route effort differs from the requested effort",
    )
    dispatch: dict[str, Callable[..., dict[str, Any]]] = {
        "create_plan": fable_advisor_mcp.create_plan,
        "revise_plan": fable_advisor_mcp.revise_plan,
        "review_plan": fable_advisor_mcp.review_plan,
    }
    result = dispatch[operation](**arguments)
    _require(
        result.get("model") == model,
        "subscription runtime model was not confirmed",
    )
    _require(
        result.get("effort") == selected_effort,
        "subscription runtime effort drifted",
    )
    used_models = result.get("used_models")
    _require(
        type(used_models) is list
        and bool(used_models)
        and all(type(value) is str and bool(value.strip()) for value in used_models),
        "subscription runtime metadata is invalid",
    )
    reviewed_primaries = fable_advisor_mcp.REVIEWED_PRIMARY_MODELS_BY_ROUTE[model]
    _require(
        bool(set(used_models).intersection(reviewed_primaries)),
        "subscription runtime metadata omitted the primary model",
    )
    allowed_runtime = fable_advisor_mcp.ALLOWED_RUNTIME_MODELS_BY_PRIMARY[model]
    _require(
        set(used_models).issubset(allowed_runtime),
        "subscription runtime metadata included an unsealed helper model",
    )
    return result
