"""Unknown keys in agent scope config must be reported."""

import copy

import pytest
from pydantic import ValidationError

from repromend.schemas.config import ScopeFileConfig


def valid_config():
    return {
        "agents": [
            {
                "name": "api",
                "owner_paths": ["src/api"],
                "test_commands": {"unit": "pytest"},
            }
        ]
    }


def test_valid_config_still_loads():
    config = ScopeFileConfig.model_validate(valid_config())

    assert config.agents[0].name == "api"


@pytest.mark.parametrize(
    ("mutate", "unknown_key"),
    [
        (lambda data: data.update(agentz=[]), "agentz"),
        (lambda data: data.update(sandbox={"imag": "python"}), "imag"),
        (
            lambda data: data.update(
                sandbox={"postgres": {"imag": "postgres"}}
            ),
            "imag",
        ),
        (lambda data: data["agents"][0].update(pathz=[]), "pathz"),
        (
            lambda data: data["agents"][0].update(
                guardrails={"max_filez": 3}
            ),
            "max_filez",
        ),
        (
            lambda data: data["agents"][0]["test_commands"].update(
                unt="pytest"
            ),
            "unt",
        ),
        (
            lambda data: data["agents"][0].update(
                proactive={"enabeld": True}
            ),
            "enabeld",
        ),
        (
            lambda data: data["agents"][0].update(
                external_services=[
                    {
                        "name": "stripe",
                        "hosts": ["api.stripe.com"],
                        "action": "alert", "hots": ["api.stripe.com"],
                    }
                ]
            ),
            "hots",
        ),
    ],
)
def test_unknown_keys_are_rejected_at_every_level(mutate, unknown_key):
    data = copy.deepcopy(valid_config())
    mutate(data)

    with pytest.raises(ValidationError) as raised:
        ScopeFileConfig.model_validate(data)

    assert unknown_key in str(raised.value)
