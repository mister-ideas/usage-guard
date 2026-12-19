"""Host-integration tests: run against a real Hermes tree when HERMES_CORE is set.

CI's host-contract job clones a pinned Hermes revision into /tmp/core and sets
HERMES_CORE. Without that variable these tests skip (the pure offline
guarantees live in test_guard.py). The mandatory assertions below run whenever
the core is provided; the two informational probes document upstream state.
"""
import importlib
import inspect
import os
import sys

import pytest

CORE = os.environ.get("HERMES_CORE", "").strip()
pytestmark = pytest.mark.skipif(not CORE, reason="HERMES_CORE not set (point it at a hermes-agent checkout)")

if CORE and str(CORE) not in sys.path:
    sys.path.insert(0, str(CORE))


def _core_au():
    return importlib.import_module("agent.account_usage")


def test_core_usage_fetchers_are_registered():
    """The guard's sources must exist as core fetchers (public API)."""
    au = _core_au()
    fetchers = getattr(au, "_USAGE_FETCHERS", {})
    assert "anthropic" in fetchers and "openai-codex" in fetchers


def test_fetch_account_usage_accepts_the_documented_arguments():
    au = _core_au()
    params = inspect.signature(au.fetch_account_usage).parameters
    assert {"provider", "base_url", "api_key"} <= set(params)
    # ``read_only`` is documented on current releases and absent on older ones;
    # the guard calls the positional form, so either shape works.


def test_anthropic_fetcher_scaling_is_a_documented_upstream_caveat(capfd):
    """Upstream's Anthropic parser passes ``fraction=True``.

    The payload's ``utilization`` is a percentage scale (its own ``limits[]``
    reports the same windows as ``percent``), so a sub-1% window arrives
    inflated. The guard reads whatever the core reports and cannot repair it
    from the public API; this probe records the state so the README caveat can
    be dropped when upstream stops scaling.
    """
    au = _core_au()
    src = inspect.getsource(au._fetch_anthropic_account_usage)
    print(f"upstream anthropic fraction=True present: {'fraction=True' in src}")
    assert isinstance("fraction=True" in src, bool)


def test_moa_defaults_mirror_the_core(guard):
    """The guard's local MoA defaults must match the core's own constants."""
    moa = importlib.import_module("hermes_cli.moa_config")
    assert [dict(s) for s in guard._MOA_DEFAULT_REFERENCE_MODELS] == [
        {k: v for k, v in slot.items()} for slot in moa.DEFAULT_MOA_REFERENCE_MODELS]
    assert dict(guard._MOA_DEFAULT_AGGREGATOR) == dict(moa.DEFAULT_MOA_AGGREGATOR)


def test_moa_normalizer_matches_the_core_on_a_sample(guard):
    """The guard's local MoA normalizer agrees with the core's on a real sample."""
    moa = importlib.import_module("hermes_cli.moa_config")
    sample = {
        "default_preset": "deep",
        "presets": {
            "deep": {
                "reference_models": [
                    {"provider": "anthropic", "model": "claude-opus-5-5"},
                    {"provider": "openai-codex", "model": "gpt-6.1-sol", "enabled": False},
                ],
                "aggregator": {"provider": "fireworks", "model": "agg"},
            },
            "off": {"enabled": False, "reference_models": [], "aggregator": {}},
        },
    }
    mine = guard._normalize_moa_config(sample)
    core = moa.normalize_moa_config(sample)
    assert set(mine["presets"]) == set(core["presets"])
    assert mine["default_preset"] == core["default_preset"]
    for name in core["presets"]:
        assert mine["presets"][name]["enabled"] == core["presets"][name]["enabled"], name
        assert ([s["provider"] for s in mine["presets"][name]["reference_models"]]
                == [s["provider"] for s in core["presets"][name]["reference_models"]]), name
        assert (mine["presets"][name]["aggregator"]["provider"]
                == core["presets"][name]["aggregator"]["provider"]), name


def test_plugin_imports_inside_runtime_tree(guard):
    assert callable(guard.register)
    assert hasattr(guard, "gate_llm_execution")


def test_aux_middleware_seam_state():
    """Records whether the pinned core lets a plugin stop auxiliary calls.

    The guard feature-detects it (``host_supports_auxiliary_execution``) and
    watches the calls instead where it is missing; this only prints the state.
    """
    from hermes_cli.middleware import VALID_MIDDLEWARE

    print(f"auxiliary_execution middleware present: {'auxiliary_execution' in VALID_MIDDLEWARE}")


def test_moa_config_surface_available():
    """The resolver the guard's provider="moa" branch depends on (stock surface)."""
    from hermes_cli.moa_config import normalize_moa_config

    cfg = normalize_moa_config({
        "default_preset": "default",
        "presets": {"default": {
            "reference_models": [{"provider": "anthropic", "model": "claude-opus-5-5"}],
            "aggregator": {"provider": "fireworks", "model": "agg"},
        }},
    })
    preset = cfg["presets"]["default"]
    assert preset["reference_models"][0]["provider"] == "anthropic"
    assert preset["aggregator"]["provider"] == "fireworks"


def test_poll_reads_secrets_under_a_multiplexed_gateway(guard):
    """Regression for 0.4.x: the usage read ran on a bare thread with an empty
    context, so under multiplexing the core's get_secret() raised
    UnscopedSecretError. Uses the real secret_scope module."""
    scope = importlib.import_module("agent.secret_scope")
    seen = []

    def fetch():
        try:
            seen.append(scope.get_secret("UG_PROBE_TOKEN"))
        except scope.UnscopedSecretError as exc:  # the 0.4.x failure
            seen.append(exc)

    mux = scope.set_multiplex_context(True)
    secrets = scope.set_secret_scope({"UG_PROBE_TOKEN": "per-turn"})
    try:
        guard._spawn_poll("ctx-host-probe", fetch, sync_timeout_s=5.0)
    finally:
        scope.reset_secret_scope(secrets)
        scope.reset_multiplex_context(mux)
    assert seen == ["per-turn"]


# ── refusal_mode: empty relies on Hermes's empty-response recovery ───────────
# These pin the two host behaviours the mode needs, so a Hermes change that
# would silently turn every refusal into "(empty)" fails here first.

class _EmptyStreakAgent:
    """The attributes the core's empty-response guard reads from an agent."""

    model = "m"
    provider = "anthropic"
    base_url = ""
    api_key = ""
    _empty_content_retries = 0


@pytest.mark.parametrize("api_mode", ["chat_completions", "anthropic_messages", "codex_responses"])
def test_an_empty_refusal_reads_as_a_repeated_empty_to_the_core(guard, api_mode):
    """Each empty refusal normalises to no content, no tool calls and no
    reasoning, and two in a row are a deterministic empty, so Hermes skips its
    remaining retries and walks the fallback chain."""
    transports = importlib.import_module("agent.transports")
    empty_guard = importlib.import_module("agent.empty_response_guard")
    refusal = guard._blocked_response(api_mode, "m", "")

    normalized = transports.get_transport(api_mode).normalize_response(refusal)
    assert not (normalized.content or "").strip()
    assert not getattr(normalized, "tool_calls", None)
    assert not getattr(normalized, "reasoning", None)

    agent = _EmptyStreakAgent()
    agent.api_mode = api_mode
    for _ in range(2):
        empty_guard.record_empty_attempt(agent, finish_reason="stop", response=refusal,
                                         observed_generation=False)
        agent._empty_content_retries += 1
    assert empty_guard.deterministic_empty(agent) is True


def test_the_core_falls_back_after_empty_responses():
    """The empty-response ladder still ends in the fallback chain."""
    ladder = importlib.import_module("agent.turn_empty_response")
    src = inspect.getsource(ladder.recover_empty_response)
    assert "_fallback_chain" in src and "_try_activate_fallback" in src


# ── delegation and auxiliary coverage through the core's real dispatch ────────

def _exhausted_cache(guard, monkeypatch, used=100):
    from datetime import datetime, timedelta, timezone

    now = datetime.now(timezone.utc)
    rec = dict(ok=True, fetched_at=now.isoformat(), plan=None, unavailable_reason=None,
               codex_rate_blocked=False,
               windows=[dict(label="Session", used_percent=used, reset_at=(now + timedelta(hours=1)).isoformat())])
    monkeypatch.setattr(guard, "_read_cache", lambda path=None: {"providers": {"anthropic": rec}})
    monkeypatch.setattr(guard, "_host_config", lambda: {})


@pytest.fixture
def core_plugins(guard, monkeypatch):
    """The guard registered through the core's own PluginContext, on a private manager."""
    from hermes_cli import plugins as plugins_mod
    from hermes_cli.plugins import PluginContext, PluginManager, PluginManifest

    mgr = PluginManager()
    monkeypatch.setattr(plugins_mod, "_plugin_manager", mgr)
    monkeypatch.setattr(plugins_mod, "_plugin_managers_by_home", {}, raising=False)
    guard._aux_leaks.clear()
    guard._session_provider.clear()
    guard.register(PluginContext(PluginManifest(name="usage-guard", source="user"), mgr))
    yield mgr
    guard._aux_leaks.clear()
    guard._session_provider.clear()


def test_the_core_blocks_delegate_task_on_the_guards_directive(guard, core_plugins, monkeypatch):
    """pre_tool_call carries tool_name/args/session_id, and the core turns the
    guard's block into the tool result instead of starting subagents."""
    from hermes_cli.plugins import get_pre_tool_call_directive

    _exhausted_cache(guard, monkeypatch)
    guard._remember_session_provider("parent-session", "anthropic")
    action, message = get_pre_tool_call_directive(
        "delegate_task", {"tasks": [{"goal": "x"}]}, session_id="parent-session")
    assert action == "block" and "did not start these subagents" in message
    action, _ = get_pre_tool_call_directive("delegate_task", {"action": "list"}, session_id="parent-session")
    assert action is None


def test_the_core_auxiliary_funnel_reaches_the_guard(guard, core_plugins, monkeypatch):
    """Every auxiliary attempt passes run_with_aux_hooks. Where the core has
    auxiliary_execution the guard refuses it (the core raises AuxiliaryCallRefused
    and the provider is never called); where it does not, the call is counted."""
    from agent import auxiliary_hooks as ah

    _exhausted_cache(guard, monkeypatch)
    sent = []

    def call():
        sent.append(1)
        return "answer"

    kwargs = dict(aux_task="title_generation", metadata={}, client=None, kwargs={"messages": []},
                  provider="anthropic", model="m", api_mode="anthropic_messages")
    if guard.host_supports_auxiliary_execution():
        with pytest.raises(ah.AuxiliaryCallRefused):
            ah.run_with_aux_hooks(call, **kwargs)
        assert sent == []
    else:
        assert ah.run_with_aux_hooks(call, **kwargs) == "answer"
        assert guard._aux_leaks == {("anthropic", "title_generation"): 1}


def test_the_core_hook_names_the_guard_uses_exist():
    from hermes_cli.plugins import VALID_HOOKS

    assert {"pre_llm_call", "pre_tool_call", "pre_auxiliary_call"} <= set(VALID_HOOKS)
