"""Play the golden Wave conversations and look at what is stored after every message.

Set MOODI_WAVE_TRANSCRIPTS to a folder to keep what each chat said, for a before and after.
"""

# ruff: noqa: F401, F811 - fixtures are imported by name

import json
import os
from dataclasses import asdict
from pathlib import Path

import pytest

from tests.test_agent import guest, mock_check_in_models
from tests.test_wave_memory import records
from tests.test_wave_offers import planner
from tests.test_wave_repeated_read import stored
from tests.wave_conversations import SCENARIOS, World, problems


@pytest.fixture
def world(planner, records, stored):
    _, fake, _, _ = planner
    mock_check_in_models(fake)
    # The scripted planner goes on top, so every model call is counted.
    return World(records, fake, stored)


@pytest.mark.parametrize("scenario", SCENARIOS, ids=lambda item: item.name)
def test_the_conversation_goes_as_it_should(world, scenario):
    seen = world.play(scenario)
    saved = world.saved()
    wrong = problems(scenario, seen, saved)
    if folder := os.environ.get("MOODI_WAVE_TRANSCRIPTS"):
        chat = {
            "name": scenario.name,
            "about": scenario.about,
            "turns": [asdict(item) for item in seen],
            "saved": saved,
            "problems": wrong,
        }
        path = Path(folder) / f"{scenario.name}.json"
        path.write_text(json.dumps(chat, ensure_ascii=False, indent=1), encoding="utf-8")
    assert not wrong, "\n".join(wrong)


def test_every_scenario_has_its_own_name():
    names = [item.name for item in SCENARIOS]
    assert len(names) == len(set(names))
