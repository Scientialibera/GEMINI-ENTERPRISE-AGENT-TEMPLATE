"""No-cloud tests for the live thinking level and temperature settings."""

import asyncio

import pytest
from gemini_shared.config.runtime_agent import apply_generation_settings, apply_runtime_model
from gemini_shared.config.runtime_config import (
    RuntimeConfig,
    get_runtime_config,
    reset_runtime_config_for_tests,
)
from gemini_shared.limits import RuntimeLimitsPlugin
from google.adk.models.llm_request import LlmRequest
from google.genai import types

BASE = {"config_revision": "test", "model": "test-model", "instruction": "test"}


def _settings(**fields):
    return RuntimeConfig(**BASE, **fields)


def test_unset_fields_default_to_the_model():
    settings = _settings()
    assert settings.thinking_level is None
    assert settings.temperature is None


@pytest.mark.parametrize("value", ["minimal", "low", "medium", "high", " HIGH "])
def test_known_thinking_levels_are_accepted(value):
    assert _settings(thinking_level=value).thinking_level == value.strip().lower()


@pytest.mark.parametrize("value", ["", "extreme", "xhigh", "none"])
def test_unknown_thinking_level_is_rejected(value):
    with pytest.raises(ValueError, match="thinking_level"):
        _settings(thinking_level=value)


@pytest.mark.parametrize("value", [-0.1, 2.1])
def test_temperature_out_of_range_is_rejected(value):
    with pytest.raises(ValueError):
        _settings(temperature=value)


def test_unset_settings_leave_the_request_untouched():
    request = LlmRequest()
    request.config.thinking_config = types.ThinkingConfig(thinking_budget=512)
    request.config.temperature = 0.4
    apply_generation_settings(request, _settings())
    assert request.config.thinking_config.thinking_budget == 512
    assert request.config.thinking_config.thinking_level is None
    assert request.config.temperature == 0.4


def test_published_level_replaces_a_budget_and_keeps_thought_display():
    request = LlmRequest()
    request.config.thinking_config = types.ThinkingConfig(
        thinking_budget=512, include_thoughts=True
    )
    apply_generation_settings(request, _settings(thinking_level="high", temperature=0.2))
    thinking = request.config.thinking_config
    assert thinking.thinking_level == types.ThinkingLevel.HIGH
    assert thinking.thinking_budget is None
    assert thinking.include_thoughts is True
    assert request.config.temperature == 0.2


def _local_env(monkeypatch, **values):
    monkeypatch.delenv("CONFIG_PARAMETER", raising=False)
    monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "test-project")
    monkeypatch.setenv("GEMINI_MODEL", "gemini-test")
    monkeypatch.setenv("AGENT_INSTRUCTION", "test instruction")
    for name, value in values.items():
        monkeypatch.setenv(name, value)
    reset_runtime_config_for_tests()


def test_local_settings_come_from_the_environment(monkeypatch):
    _local_env(monkeypatch, THINKING_LEVEL="medium", TEMPERATURE="0.7")
    config = get_runtime_config()
    assert config.thinking_level == "medium"
    assert config.temperature == 0.7


def test_empty_local_settings_keep_model_defaults(monkeypatch):
    _local_env(monkeypatch, THINKING_LEVEL="", TEMPERATURE="")
    config = get_runtime_config()
    assert config.thinking_level is None
    assert config.temperature is None


def test_agent_callback_applies_live_settings(monkeypatch):
    _local_env(monkeypatch, THINKING_LEVEL="low", TEMPERATURE="1.0")
    request = LlmRequest()
    apply_runtime_model(None, request)
    assert request.model == "gemini-test"
    assert request.config.thinking_config.thinking_level == types.ThinkingLevel.LOW
    assert request.config.temperature == 1.0


def test_plugin_applies_live_settings_to_every_model_call(monkeypatch):
    # The plugin covers workflow stages, which set no callback of their own.
    _local_env(monkeypatch, THINKING_LEVEL="high")
    request = LlmRequest()
    asyncio.run(
        RuntimeLimitsPlugin().before_model_callback(callback_context=None, llm_request=request)
    )
    assert request.model == "gemini-test"
    assert request.config.thinking_config.thinking_level == types.ThinkingLevel.HIGH
