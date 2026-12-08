"""Validator settings read by export_config and handed to the validators."""

import pytest

from research_environment_api.modules.sharing_management import export_config
from research_environment_api.modules.sharing_management import export_validators as v


def test_defaults_reach_the_validators(monkeypatch):
    for name in (
        "MODEL_EXPORT_TEXT_BUDGETS",
        "MODEL_EXPORT_TEXT_BUDGET_BYTES",
        "MODEL_EXPORT_ROW_LINES",
        "MODEL_EXPORT_R_TABLE_ROWS",
        "MODEL_EXPORT_MEMBER_INFLATE_MAX_BYTES",
    ):
        monkeypatch.delenv(name, raising=False)
    limits = export_config.validator_limits(export_config.load())
    defaults = v.Limits()
    assert limits.text_budgets == defaults.text_budgets
    assert limits.text_budget_bytes == defaults.text_budget_bytes
    assert limits.row_lines == defaults.row_lines
    assert limits.r_table_rows == defaults.r_table_rows
    assert limits.member_inflate_max_bytes == defaults.member_inflate_max_bytes


def test_text_budgets_override_per_format(monkeypatch):
    monkeypatch.setenv("MODEL_EXPORT_TEXT_BUDGETS", "gguf=4194304, keras=1048576")
    monkeypatch.setenv("MODEL_EXPORT_TEXT_BUDGET_BYTES", "4096")
    monkeypatch.setenv("MODEL_EXPORT_ROW_LINES", "8")
    limits = export_config.validator_limits(export_config.load())
    assert limits.text_budget("gguf") == 4194304
    assert limits.text_budget("keras") == 1048576
    assert limits.text_budget("onnx") == dict(v.DEFAULT_TEXT_BUDGETS)["onnx"]
    assert limits.text_budget("unlisted") == 4096
    assert limits.row_lines == 8


@pytest.mark.parametrize(
    "value", ["gguf", "gguf=", "gguf=0", "gguf=-5", "gguf=big", "parquet=1024"]
)
def test_bad_text_budgets(monkeypatch, value):
    monkeypatch.setenv("MODEL_EXPORT_TEXT_BUDGETS", value)
    with pytest.raises(ValueError):
        export_config.load()
