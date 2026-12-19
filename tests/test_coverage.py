"""Where the guard checks a request beyond the main loop.

- A provider plugin whose own policy refuses before a billed request (the Claude
  subscription plugin's ``extra_usage: ask/stop``) is handed over, never gated twice;
  under ``allow``/``notify`` the guard keeps gating it.
- ``delegate_task`` is refused up front when the provider its children would use is
  confirmed at its limit, and never on a stale or missing reading.
- Auxiliary calls are refused through ``auxiliary_execution`` where Hermes has it,
  and counted in ``/usage-guard`` where it does not.
"""
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

NOW = datetime.now(timezone.utc)
RESET = (NOW + timedelta(hours=2)).isoformat()
SDK = "claude-subscription-directsdk-experimental"


def record(*used, fetched_at=None):
    labels = ["Session", "Weekly"]
    return dict(ok=True, fetched_at=fetched_at or NOW.isoformat(), plan=None,
                unavailable_reason=None, codex_rate_blocked=False,
                windows=[dict(label=labels[i], used_percent=u, reset_at=RESET) for i, u in enumerate(used)])


def reader(guard, **settings):
    policy = dict(guard.DEFAULTS)
    policy.update(settings)
    return lambda key, default=None: policy.get(key, default)


def host_config(extra_usage=None, delegation_provider=None):
    config = {"plugins": {"entries": {}}}
    if extra_usage is not None:
        config["plugins"]["entries"][SDK] = {"settings": {"extra_usage": extra_usage}}
    if delegation_provider is not None:
        config["delegation"] = {"provider": delegation_provider}
    return config


@pytest.fixture(autouse=True)
def _fresh_state(guard):
    guard._aux_leaks.clear()
    guard._aux_mode["value"] = "watch"
    guard._native_config_cache.clear()
    guard._session_provider.clear()
    yield
    guard._aux_leaks.clear()
    guard._aux_mode["value"] = "watch"
    guard._session_provider.clear()


def cached(guard, providers, config=None):
    """Patch the cache, forbid usage reads, and supply the profile's config.yaml."""
    stack = [
        patch.object(guard, "_read_cache", return_value={"providers": providers}),
        patch.object(guard, "_spawn_poll_for_source", side_effect=AssertionError("no usage read here")),
        patch.object(guard, "_host_config", return_value=config or host_config()),
    ]

    class _Ctx:
        def __enter__(self):
            for p in stack:
                p.__enter__()

        def __exit__(self, *exc):
            for p in reversed(stack):
                p.__exit__(*exc)

    return _Ctx()


def run_gate(guard, provider, settings, api_mode="chat_completions"):
    next_call = MagicMock(return_value="sent")
    out = guard.gate_llm_execution(reader(guard, **settings), provider=provider, model="m",
                                   api_mode=api_mode, request={"messages": []}, next_call=next_call)
    return out, next_call


# ── providers that enforce the limit themselves ──────────────────────────────

@pytest.mark.parametrize("mode", ["stop", "ask", " STOP "])
def test_a_provider_whose_own_policy_refuses_is_handed_over(guard, mode):
    settings = dict(provider_keys=[SDK], provider_sources={SDK: "anthropic"})
    with cached(guard, {"anthropic": record(100)}, host_config(extra_usage=mode)):
        out, next_call = run_gate(guard, SDK, settings)
    assert out == "sent" and next_call.call_count == 1


@pytest.mark.parametrize("mode", [None, "notify", "allow", "typo"])
def test_the_same_provider_stays_gated_while_its_policy_does_not_refuse(guard, mode):
    settings = dict(provider_keys=[SDK], provider_sources={SDK: "anthropic"})
    with cached(guard, {"anthropic": record(100)}, host_config(extra_usage=mode)):
        out, next_call = run_gate(guard, SDK, settings)
    assert next_call.call_count == 0
    assert getattr(out, "usage_guard_blocked", False) is True


def test_hand_over_only_concerns_the_provider_that_has_the_policy(guard):
    """``extra_usage: stop`` covers the Claude subscription provider, not the
    built-in anthropic provider that reads the same usage source."""
    with cached(guard, {"anthropic": record(100)}, host_config(extra_usage="stop")):
        out, next_call = run_gate(guard, "anthropic", {})
    assert next_call.call_count == 0 and out.usage_guard_blocked is True


def test_status_names_a_handed_over_provider_and_does_not_colour_the_view(guard):
    settings = dict(provider_keys=[SDK, "anthropic"], provider_sources={SDK: "anthropic", "anthropic": "anthropic"})
    with cached(guard, {"anthropic": record(10)}, host_config(extra_usage="stop")):
        out = guard.guard_status(reader(guard, **settings))
        text = guard.format_status(out)
    sdk = next(p for p in out["providers"] if p["provider"] == SDK)
    assert sdk["state"] == "native" and out["state"] == "ok"
    assert "handed over to the provider's own limit policy" in text
    assert "extra_usage is stop" in text


def test_host_config_is_read_from_the_profile_not_cached_forever(guard, monkeypatch):
    calls = []
    fake = SimpleNamespace(load_config_readonly=lambda: calls.append(1) or host_config(extra_usage="stop"))
    monkeypatch.setitem(__import__("sys").modules, "hermes_cli", SimpleNamespace(config=fake))
    monkeypatch.setitem(__import__("sys").modules, "hermes_cli.config", fake)
    guard._native_config_cache.clear()
    assert guard._native_guard(SDK) == "stop"
    assert guard._native_guard(SDK) == "stop"
    assert len(calls) == 1  # cached within the TTL
    monkeypatch.setattr(guard, "_NATIVE_CONFIG_TTL_S", 0.0)
    guard._native_guard(SDK)
    assert len(calls) == 2  # re-read once the TTL has passed


# ── delegation ───────────────────────────────────────────────────────────────

def remember(guard, session_id, provider):
    guard.shape_llm_request(reader(guard), provider=provider, session_id=session_id, request={})


def delegate(guard, session_id="s1", **args):
    return guard.gate_delegation(reader(guard), tool_name="delegate_task",
                                 args={"tasks": [{"goal": "x"}], **args}, session_id=session_id)


def test_delegation_is_refused_when_the_parent_provider_is_at_its_limit(guard):
    remember(guard, "s1", "anthropic")
    with cached(guard, {"anthropic": record(100, 40)}):
        out = delegate(guard)
    assert out["action"] == "block"
    assert "did not start these subagents" in out["message"]
    assert "Session window is at 100% used" in out["message"]
    assert "`anthropic`" in out["message"]


@pytest.mark.parametrize("action", ["spawn", "continue", " Spawn "])
def test_every_action_that_starts_requests_is_checked(guard, action):
    remember(guard, "s1", "anthropic")
    with cached(guard, {"anthropic": record(100)}):
        assert delegate(guard, action=action)["action"] == "block"


@pytest.mark.parametrize("action", ["list", "steer", "stop"])
def test_live_control_of_running_children_is_never_blocked(guard, action):
    remember(guard, "s1", "anthropic")
    with cached(guard, {"anthropic": record(100)}):
        assert delegate(guard, action=action) is None


def test_delegation_passes_under_the_limit(guard):
    remember(guard, "s1", "anthropic")
    with cached(guard, {"anthropic": record(80)}):
        assert delegate(guard) is None


def test_a_stale_reading_never_blocks_delegation(guard):
    """Only a confirmed exhausted window blocks here; the children's own requests
    still go through the llm_execution gate, which reads usage first."""
    remember(guard, "s1", "anthropic")
    old = (NOW - timedelta(days=1)).isoformat()
    with cached(guard, {"anthropic": record(100, fetched_at=old)}):
        assert delegate(guard) is None
    with cached(guard, {}):
        assert delegate(guard) is None


def test_a_pinned_delegation_provider_is_what_counts(guard):
    remember(guard, "s1", "anthropic")
    providers = {"anthropic": record(10), "openai-codex": record(100)}
    with cached(guard, providers, host_config(delegation_provider="openai-codex")):
        assert delegate(guard)["action"] == "block"
    with cached(guard, {"anthropic": record(100)}, host_config(delegation_provider="openrouter")):
        assert delegate(guard) is None  # children run on a provider the guard does not gate


def test_delegation_to_a_handed_over_provider_is_left_to_that_provider(guard):
    settings = dict(provider_keys=[SDK], provider_sources={SDK: "anthropic"})
    guard.shape_llm_request(reader(guard, **settings), provider=SDK, session_id="s1", request={})
    with cached(guard, {"anthropic": record(100)}, host_config(extra_usage="stop")):
        out = guard.gate_delegation(reader(guard, **settings), tool_name="delegate_task",
                                    args={"tasks": []}, session_id="s1")
    assert out is None


def test_other_tools_and_unknown_sessions_pass(guard):
    with cached(guard, {"anthropic": record(100)}):
        assert guard.gate_delegation(reader(guard), tool_name="terminal", args={}, session_id="s1") is None
        assert delegate(guard, session_id="never-seen") is None


def test_a_delegation_check_that_fails_never_raises(guard):
    remember(guard, "s1", "anthropic")
    with patch.object(guard, "_host_config", side_effect=RuntimeError("boom")):
        assert delegate(guard) is None


# ── auxiliary calls ──────────────────────────────────────────────────────────

def aux(guard, provider="anthropic", **settings):
    next_call = MagicMock(return_value="answer")
    out = guard.gate_auxiliary_execution(reader(guard, **settings), provider=provider, model="m",
                                         api_mode="anthropic_messages", aux_task="compression",
                                         request={"messages": []}, next_call=next_call)
    return out, next_call


def test_auxiliary_call_at_the_limit_is_refused_as_an_error_marker(guard):
    with cached(guard, {"anthropic": record(100)}):
        out, next_call = aux(guard)
    assert next_call.call_count == 0
    assert out.auxiliary_refused is True and out.usage_guard_blocked is True
    # The host reads the refusal text from the chat-completions shape.
    assert "did not send this request" in out.choices[0].message.content


def test_auxiliary_refusal_keeps_a_reason_under_refusal_mode_empty(guard):
    with cached(guard, {"anthropic": record(100)}):
        out, next_call = aux(guard, refusal_mode="empty")
    assert next_call.call_count == 0 and out.auxiliary_refused is True
    assert out.choices[0].message.content


def test_auxiliary_call_under_the_limit_or_ungated_is_sent(guard):
    with cached(guard, {"anthropic": record(50)}):
        out, next_call = aux(guard)
    assert out == "answer" and next_call.call_count == 1
    with cached(guard, {"anthropic": record(100)}):
        out, next_call = aux(guard, provider="openrouter")
    assert out == "answer" and next_call.call_count == 1


def watch(guard, provider="anthropic", task="title_generation"):
    return guard.watch_auxiliary_call(reader(guard), provider=provider, aux_task=task, model="m")


def test_watch_mode_counts_auxiliary_calls_that_reach_a_provider_at_its_limit(guard):
    with cached(guard, {"anthropic": record(100)}):
        assert watch(guard) is None
        watch(guard)
        watch(guard, task="compression")
        out = guard.guard_status(reader(guard))
        text = guard.format_status(out)
    assert out["auxiliary"] == "watch"
    assert {(x["aux_task"], x["count"]) for x in out["auxiliary_leaks"]} == {("title_generation", 2), ("compression", 1)}
    assert "watched only" in text
    assert "2 title_generation call(s) reached anthropic at the limit" in text


def test_watch_mode_ignores_calls_under_the_limit_stale_or_ungated(guard):
    old = (NOW - timedelta(days=1)).isoformat()
    for providers, provider in (({"anthropic": record(40)}, "anthropic"),
                                ({"anthropic": record(100, fetched_at=old)}, "anthropic"),
                                ({"anthropic": record(100)}, "openrouter")):
        with cached(guard, providers):
            watch(guard, provider=provider)
    assert guard._aux_leaks == {}


def test_the_watcher_stands_down_while_the_middleware_gates(guard):
    guard._aux_mode["value"] = "gate"
    with cached(guard, {"anthropic": record(100)}):
        watch(guard)
        text = guard.format_status(guard.guard_status(reader(guard)))
    assert guard._aux_leaks == {}
    assert "refused at the limit too" in text


def test_register_gates_auxiliary_calls_on_a_host_that_has_the_kind(guard):
    seen = {"mw": [], "hooks": []}

    class Ctx:
        def get_config(self, key, default=None):
            return default

        def register_middleware(self, kind, fn):
            seen["mw"].append(kind)

        def register_hook(self, name, fn):
            seen["hooks"].append(name)

    with patch.object(guard, "host_supports_auxiliary_execution", return_value=True):
        guard.register(Ctx())
    assert "auxiliary_execution" in seen["mw"] and guard._aux_mode["value"] == "gate"
    seen = {"mw": [], "hooks": []}
    with patch.object(guard, "host_supports_auxiliary_execution", return_value=False):
        guard.register(Ctx())
    assert "auxiliary_execution" not in seen["mw"] and guard._aux_mode["value"] == "watch"
    assert "pre_auxiliary_call" in seen["hooks"]


def test_status_lists_what_the_guard_checks(guard):
    with cached(guard, {}):
        text = guard.format_status(guard.guard_status(reader(guard)))
    assert "subagents, cron, background reviews" in text
    assert "delegate_task before it starts subagents" in text
    assert "**" not in text and "`" not in text  # Desktop shows command output as plain text
