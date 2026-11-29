"""The scoring prompt's response section, held to the model that parses it.

The prompt tells the model which fields it may leave out and what each one
then means. If that table drifted from `Graded`'s defaults, an omission would
silently mean something other than what the model was told.
"""

from __future__ import annotations

import json
import re

import pytest

from curated_feed.models import Graded, Response
from curated_feed.policy import default_prompt_path

REQUIRED_FIELDS = {"index", "consequence"}
DEFAULT_ROW = re.compile(r"^\|\s*(?P<fields>`[^|]+`)\s*\|\s*`(?P<default>[^`]+)`\s*\|$")
JSON_BLOCK = re.compile(r"```json\n(?P<body>.*?)\n```", re.DOTALL)


@pytest.fixture(scope="module")
def response_section() -> str:
    text = default_prompt_path().read_text(encoding="utf-8")
    return text[text.index("## 8. Response") :]


def documented_defaults(section: str) -> dict[str, object]:
    defaults = {}
    for line in section.splitlines():
        if match := DEFAULT_ROW.match(line.strip()):
            for field in re.findall(r"`(\w+)`", match["fields"]):
                defaults[field] = json.loads(match["default"])
    return defaults


def model_default(field: str) -> object:
    info = Graded.model_fields[field]
    return info.get_default(call_default_factory=True)


class TestDefaults:
    def test_every_optional_field_has_a_documented_default(self, response_section):
        optional = set(Graded.model_fields) - REQUIRED_FIELDS

        assert set(documented_defaults(response_section)) == optional

    def test_each_documented_default_is_the_models(self, response_section):
        for field, default in documented_defaults(response_section).items():
            assert model_default(field) == default, field


class TestExample:
    def test_the_shape_shown_is_a_valid_response(self, response_section):
        (block,) = JSON_BLOCK.findall(response_section)

        Response.model_validate_json(block)

    def test_it_shows_a_record_in_the_short_form(self, response_section):
        (block,) = JSON_BLOCK.findall(response_section)
        records = Response.model_validate_json(block).graded

        assert any(record.model_fields_set == REQUIRED_FIELDS for record in records)

    def test_it_asks_for_minified_json(self, response_section):
        assert "minified" in response_section
