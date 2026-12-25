import pytest

import manage

SETTINGS = {"gemini_api_key": "sk-secret", "system_instruction": "x" * 200,
            "proactive": {"messaging_probability": 0.3, "research_enabled": True, "research_interval_hours": 4, "research_topics_seed": ""}}


def test_show_hides_secrets():
    text = manage.show(SETTINGS)
    assert "sk-secret" not in text and "proactive.messaging_probability = 0.3" in text


@pytest.mark.parametrize("name,raw,value", [("proactive.messaging_probability", "1", 1), ("proactive.research_enabled", "false", False),
                                            ("proactive.research_topics_seed", "космос", "космос"), ("mcp_servers_config", "{}", "{}")])
def test_good_values(name, raw, value):
    assert manage.new_value(SETTINGS, name, raw) == (name, value)


@pytest.mark.parametrize("name,raw", [("nope", "1"), ("proactive.nope", "1"), ("proactive.research_enabled", "1"),
                                      ("proactive.research_interval_hours", '"4"'), ("mcp_servers_config", "[]"),
                                      ("mcp_servers_config", "{"), ("system_instruction", "  ")])
def test_bad_values_are_refused(name, raw):
    with pytest.raises(ValueError):
        manage.new_value(SETTINGS, name, raw)
