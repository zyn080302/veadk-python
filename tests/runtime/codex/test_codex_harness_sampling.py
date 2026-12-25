"""Harness sampling must survive the actual Codex compatibility boundary."""

import pytest
from google.genai import types

from veadk import Agent
from veadk.cloud.harness_app.types import HarnessOverrides
from veadk.cloud.harness_app.utils import _apply_sampling_overrides
from veadk.runtime.compat import check_agent_runtime_support


def make_agent():
    return Agent(
        name="sampling",
        runtime="codex",
        model_name="synthetic",
        model_api_base="http://127.0.0.1:1/v1",
        model_api_key="synthetic",
        model_api_key_name="",
    )


def test_harness_sampling_is_accepted_by_codex():
    agent = make_agent()
    _apply_sampling_overrides(
        agent,
        HarnessOverrides(
            max_tokens=256,
            temperature=0.2,
            top_p=0.8,
            presence_penalty=0.1,
            frequency_penalty=0.3,
        ),
    )
    check_agent_runtime_support(agent, "codex")


@pytest.mark.parametrize("runtime", ["piagent", "dsh"])
def test_other_runtimes_still_reject_unsupported_sampling(runtime):
    agent = make_agent()
    agent.generate_content_config = types.GenerateContentConfig(max_output_tokens=256)
    with pytest.raises(ValueError, match="max_output_tokens"):
        check_agent_runtime_support(agent, runtime)


def test_codex_still_rejects_unimplemented_generation_fields():
    agent = make_agent()
    agent.generate_content_config = types.GenerateContentConfig(stop_sequences=["stop"])
    with pytest.raises(ValueError, match="stop_sequences"):
        check_agent_runtime_support(agent, "codex")


def test_current_harness_cap_overrides_old_extra_body():
    from veadk.runtime.codex.sampling import model_body

    agent = make_agent()
    assert model_body(agent)["max_output_tokens"] == 4096
    agent.model_extra_config = {"extra_body": {"max_output_tokens": 1024}}
    _apply_sampling_overrides(agent, HarnessOverrides(max_tokens=256, temperature=0.2))
    assert model_body(agent) == {"max_output_tokens": 256, "temperature": 0.2}


@pytest.mark.parametrize("value", [True, 0, -1, "256", 1.2, None])
def test_invalid_output_cap_is_rejected(value):
    from veadk.runtime.codex.sampling import model_body

    agent = make_agent()
    agent.model_extra_config = {"extra_body": {"max_output_tokens": value}}
    with pytest.raises(ValueError, match="max_output_tokens"):
        model_body(agent)
