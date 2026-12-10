"""Export settings read from the environment: numbers and list entries."""

import dataclasses
import os

import pytest

from research_environment_api.modules.sharing_management import export_config

NUMERIC = (
    "MODEL_EXPORT_MAX_BYTES",
    "MODEL_EXPORT_LINK_EXPIRY_SECONDS",
    "MODEL_EXPORT_USER_LIMIT_BYTES",
    "MODEL_EXPORT_USER_LIMIT_COUNT",
    "MODEL_EXPORT_USER_LIMIT_WINDOW_SECONDS",
    "MODEL_EXPORT_CONTENT_SCAN_BYTES",
    "MODEL_EXPORT_USER_REFUSAL_LIMIT",
    "MODEL_EXPORT_VALIDATOR_FAILURE_LIMIT",
    "MODEL_EXPORT_BUCKET_LIMIT_BYTES",
    "MODEL_EXPORT_SAFETENSORS_HEADER_MAX_BYTES",
    "MODEL_EXPORT_READ_BUDGET_BYTES",
    "MODEL_EXPORT_VALIDATOR_MEMORY_BYTES",
    "MODEL_EXPORT_VALIDATOR_TIMEOUT_SECONDS",
    "MODEL_EXPORT_VALIDATION_SLOTS",
    "MODEL_EXPORT_VALIDATION_SLOT_WAIT_SECONDS",
    "MODEL_EXPORT_COPY_ALLOWANCE_SECONDS",
    "MODEL_EXPORT_MAX_READS",
    "MODEL_EXPORT_TEXT_BUDGET_BYTES",
    "MODEL_EXPORT_ROW_LINES",
    "MODEL_EXPORT_R_TABLE_ROWS",
    "MODEL_EXPORT_MEMBER_INFLATE_MAX_BYTES",
    "MODEL_EXPORT_RELEASE_HOLD_SECONDS",
    "MODEL_EXPORT_MAX_PENDING_PER_USER",
    "MODEL_EXPORT_STAFF_LINK_SECONDS",
    "MODEL_EXPORT_MAX_BYTES_HELD",
    "MODEL_EXPORT_USER_LIMIT_BYTES_HELD",
    "MODEL_EXPORT_HELD_LINK_SECONDS",
    "MODEL_EXPORT_HELD_COPY_ALLOWANCE_SECONDS",
    "MODEL_EXPORT_UNRELEASED_COPY_DAYS",
    "MODEL_EXPORT_RELEASED_LINK_WINDOW_SECONDS",
    "MODEL_EXPORT_REQUEST_BUDGET_SECONDS",
)
ZERO_ALLOWED = (
    "MODEL_EXPORT_USER_LIMIT_BYTES",
    "MODEL_EXPORT_USER_LIMIT_COUNT",
    "MODEL_EXPORT_USER_REFUSAL_LIMIT",
    "MODEL_EXPORT_VALIDATOR_FAILURE_LIMIT",
    "MODEL_EXPORT_BUCKET_LIMIT_BYTES",
    "MODEL_EXPORT_VALIDATION_SLOTS",
    "MODEL_EXPORT_VALIDATION_SLOT_WAIT_SECONDS",
    "MODEL_EXPORT_MAX_PENDING_PER_USER",
    "MODEL_EXPORT_USER_LIMIT_BYTES_HELD",
    "MODEL_EXPORT_UNRELEASED_COPY_DAYS",
)


@pytest.fixture(autouse=True)
def clean_environment(monkeypatch):
    for name in list(os.environ):
        if name.startswith("MODEL_EXPORT_"):
            monkeypatch.delenv(name)


def test_the_list_covers_every_whole_number_setting():
    """Every int field of the configuration is read from a variable in NUMERIC."""
    int_fields = [
        f.name for f in dataclasses.fields(export_config.ExportConfig) if f.type is int
    ]
    assert len(int_fields) + len(export_config.READ_WHERE_USED) == len(NUMERIC)
    assert set(export_config.READ_WHERE_USED) <= set(NUMERIC)
    assert set(export_config.ZERO_ALLOWED) == set(ZERO_ALLOWED)


def test_defaults_load():
    cfg = export_config.load()
    assert cfg.validator_failure_limit == 2
    assert cfg.extra_safetensors_dtypes == () and cfg.extra_ggml_types == ()


@pytest.mark.parametrize("name", NUMERIC)
@pytest.mark.parametrize("value", ["-1", "-100", "1.5", "ten", "1e3", "0x10"])
def test_negative_and_malformed_numbers_are_rejected(monkeypatch, name, value):
    monkeypatch.setenv(name, value)
    with pytest.raises(export_config.ConfigurationError) as error:
        export_config.load()
    assert name in str(error.value)


@pytest.mark.parametrize("name", NUMERIC)
def test_zero(monkeypatch, name):
    """0 is accepted where it means "no limit" or "no wait", rejected elsewhere."""
    monkeypatch.setenv(name, "0")
    if name in ZERO_ALLOWED:
        export_config.load()
    else:
        with pytest.raises(export_config.ConfigurationError) as error:
            export_config.load()
        assert f"{name} must be 1 or more" in str(error.value)


@pytest.mark.parametrize("name", NUMERIC)
def test_positive_and_blank(monkeypatch, name):
    defaults = export_config.load()
    monkeypatch.setenv(name, " 7 ")
    if name in export_config.READ_WHERE_USED:
        export_config.load()
        assert export_config.READ_WHERE_USED[name]() == 7
    else:
        assert export_config.load() != defaults
    monkeypatch.setenv(name, "  ")
    assert export_config.load() == defaults


def test_configuration_error_is_a_value_error():
    assert issubclass(export_config.ConfigurationError, ValueError)


class TestExtraEntries:
    DTYPES = "MODEL_EXPORT_SAFETENSORS_EXTRA_DTYPES"
    TYPES = "MODEL_EXPORT_GGUF_EXTRA_TYPES"

    def test_well_formed(self, monkeypatch):
        monkeypatch.setenv(self.DTYPES, " F128:128 , I128:128,")
        monkeypatch.setenv(self.TYPES, "90:32:20, 91:1:4")
        cfg = export_config.load()
        assert cfg.extra_safetensors_dtypes == (("F128", 128), ("I128", 128))
        assert cfg.extra_ggml_types == (("90", 32, 20), ("91", 1, 4))

    @pytest.mark.parametrize(
        "value",
        [
            "F128",
            "F128:",
            ":128",
            "F128:128:1",
            "F128:0",
            "F128:-8",
            "F128:eight",
            "F128:1.5",
            "F 128:128",
            "F128=128",
            "F128:128,F128:64",
            "F128:128;I128:128",
            "1F:8",
        ],
    )
    def test_bad_dtypes(self, monkeypatch, value):
        monkeypatch.setenv(self.DTYPES, value)
        with pytest.raises(export_config.ConfigurationError) as error:
            export_config.load()
        assert self.DTYPES in str(error.value)

    @pytest.mark.parametrize(
        "value",
        [
            "90",
            "90:32",
            "90:32:20:1",
            "90:0:20",
            "90:32:0",
            "90:-32:20",
            "90:32:-20",
            "-1:32:20",
            "Q9:32:20",
            "90:x:20",
            "90:32:20,90:1:4",
            "90::20",
        ],
    )
    def test_bad_types(self, monkeypatch, value):
        monkeypatch.setenv(self.TYPES, value)
        with pytest.raises(export_config.ConfigurationError) as error:
            export_config.load()
        assert self.TYPES in str(error.value)


@pytest.mark.parametrize(
    "value, mode",
    [
        (None, "hold_all"),
        ("", "hold_all"),
        ("hold_all", "hold_all"),
        ("AUTO", "auto"),
        ("auto ", "auto"),
    ],
)
def test_release_mode(monkeypatch, value, mode):
    # auto is only accepted with the content checks enforced (below).
    monkeypatch.setenv("MODEL_EXPORT_CONTENT_CHECKS", "enforce")
    if value is None:
        monkeypatch.delenv("MODEL_EXPORT_RELEASE_MODE", raising=False)
    else:
        monkeypatch.setenv("MODEL_EXPORT_RELEASE_MODE", value)
    cfg = export_config.load()
    assert cfg.release_mode == mode
    assert cfg.holds_for_release == (mode == "hold_all")


@pytest.mark.parametrize("value", ["hold-all", "off", "manual"])
def test_invalid_release_mode_turns_export_off(monkeypatch, value):
    monkeypatch.setenv("MODEL_EXPORT_RELEASE_MODE", value)
    with pytest.raises(export_config.ConfigurationError):
        export_config.load()


@pytest.mark.parametrize(
    "value, mode",
    [
        (None, "advisory"),
        ("", "advisory"),
        ("   ", "advisory"),
        ("advisory", "advisory"),
        ("ENFORCE", "enforce"),
        (" enforce ", "enforce"),
        ("Off", "off"),
    ],
)
def test_content_checks(monkeypatch, value, mode):
    if value is None:
        monkeypatch.delenv("MODEL_EXPORT_CONTENT_CHECKS", raising=False)
    else:
        monkeypatch.setenv("MODEL_EXPORT_CONTENT_CHECKS", value)
    cfg = export_config.load()
    assert cfg.content_checks == mode
    assert cfg.content_checks_enforced == (mode == "enforce")
    assert cfg.content_checks_run == (mode != "off")


@pytest.mark.parametrize(
    "value", ["advise", "on", "true", "0", "enforced", "light", "advisory,off"]
)
def test_invalid_content_checks_turns_export_off(monkeypatch, value):
    monkeypatch.setenv("MODEL_EXPORT_CONTENT_CHECKS", value)
    with pytest.raises(export_config.ConfigurationError) as error:
        export_config.load()
    assert "MODEL_EXPORT_CONTENT_CHECKS" in str(error.value)


@pytest.mark.parametrize("checks", [None, "", "advisory", "off", "OFF"])
def test_checks_that_do_not_refuse_need_the_hold(monkeypatch, checks):
    """Without the enforced checks and without the hold, nothing would judge
    what a file holds: each setting is valid, the pair is not."""
    monkeypatch.setenv("MODEL_EXPORT_RELEASE_MODE", "auto")
    if checks is None:
        monkeypatch.delenv("MODEL_EXPORT_CONTENT_CHECKS", raising=False)
    else:
        monkeypatch.setenv("MODEL_EXPORT_CONTENT_CHECKS", checks)
    with pytest.raises(export_config.ConfigurationError) as error:
        export_config.load()
    assert "MODEL_EXPORT_CONTENT_CHECKS" in str(error.value)
    assert "MODEL_EXPORT_RELEASE_MODE" in str(error.value)


@pytest.mark.parametrize(
    "mode, checks",
    [
        ("auto", "enforce"),
        ("hold_all", "enforce"),
        ("hold_all", "advisory"),
        ("hold_all", "off"),
    ],
)
def test_the_pairs_that_load(monkeypatch, mode, checks):
    monkeypatch.setenv("MODEL_EXPORT_RELEASE_MODE", mode)
    monkeypatch.setenv("MODEL_EXPORT_CONTENT_CHECKS", checks)
    cfg = export_config.load()
    assert cfg.release_mode == mode and cfg.content_checks == checks


def test_staff_list(monkeypatch):
    monkeypatch.setenv("MODEL_EXPORT_STAFF", " Reviewer@Example.org, ,b@example.org")
    assert export_config.load().staff == ("b@example.org", "reviewer@example.org")


@pytest.mark.parametrize(
    "value", ["reviewer", "a@b", "a b@example.org", "@example.org"]
)
def test_malformed_staff_entry_turns_export_off(monkeypatch, value):
    monkeypatch.setenv("MODEL_EXPORT_STAFF", f"ok@example.org,{value}")
    with pytest.raises(export_config.ConfigurationError):
        export_config.load()


def test_validation_fits_the_request_budget(monkeypatch):
    monkeypatch.setenv("MODEL_EXPORT_VALIDATOR_TIMEOUT_SECONDS", "60")
    monkeypatch.setenv("MODEL_EXPORT_VALIDATION_SLOT_WAIT_SECONDS", "5")
    cfg = export_config.load()
    assert cfg.request_budget_seconds == 45
    assert cfg.validation_timeout_seconds == 35
    monkeypatch.setenv("MODEL_EXPORT_VALIDATOR_TIMEOUT_SECONDS", "20")
    assert export_config.load().validation_timeout_seconds == 20


class TestEveryFileType:
    """MODEL_EXPORT_ALLOWED_EXTENSIONS and its ANY_TYPE entry."""

    NAME = "MODEL_EXPORT_ALLOWED_EXTENSIONS"

    def test_the_default_list_is_the_model_formats(self):
        cfg = export_config.load()
        assert cfg.every_type_allowed is False
        assert cfg.configured_extensions == tuple(
            export_config.normalise_extension(e)
            for e in export_config.DEFAULT_ALLOWED_EXTENSIONS.split(",")
        )

    @pytest.mark.parametrize("value", ["*", " * ", "*,.pt", ".pt , *"])
    def test_the_wildcard_is_recognised(self, monkeypatch, value):
        monkeypatch.setenv(self.NAME, value)
        cfg = export_config.load()
        assert cfg.every_type_allowed is True
        assert export_config.ANY_TYPE in cfg.configured_extensions

    def test_the_wildcard_keeps_its_own_shape(self):
        """No leading dot is added to it: it is not an extension."""
        assert export_config.normalise_extension(" * ") == export_config.ANY_TYPE
        assert export_config.normalise_extension("pt") == ".pt"

    @pytest.mark.parametrize("value", [".pt,.onnx", "pt", ""])
    def test_a_plain_list_is_not_the_wildcard(self, monkeypatch, value):
        monkeypatch.setenv(self.NAME, value)
        assert export_config.load().every_type_allowed is False

    def test_the_hold_is_the_rollback_switch(self, monkeypatch):
        """One variable turns it on; the hold decides whether it has effect."""
        monkeypatch.setenv(self.NAME, "*")
        monkeypatch.setenv("MODEL_EXPORT_RELEASE_MODE", "hold_all")
        assert export_config.load().holds_for_release is True
        monkeypatch.setenv(self.NAME, ".pt")
        assert export_config.load().every_type_allowed is False

    def test_without_the_hold_it_loads_and_warns(self, monkeypatch, caplog):
        """Settings stay valid; the warning says the entry has no effect."""
        monkeypatch.setenv(self.NAME, "*")
        monkeypatch.setenv("MODEL_EXPORT_RELEASE_MODE", "auto")
        monkeypatch.setenv("MODEL_EXPORT_CONTENT_CHECKS", "enforce")
        monkeypatch.setattr(export_config, "_warned", set())
        with caplog.at_level("WARNING"):
            cfg = export_config.load()
        assert cfg.every_type_allowed is True and cfg.holds_for_release is False
        assert "no effect" in caplog.text and self.NAME in caplog.text

    def test_with_the_hold_there_is_no_warning(self, monkeypatch, caplog):
        monkeypatch.setenv(self.NAME, "*")
        monkeypatch.setenv("MODEL_EXPORT_STAFF", "reviewer@example.org")
        monkeypatch.setattr(export_config, "_warned", set())
        with caplog.at_level("WARNING"):
            export_config.load()
        assert "no effect" not in caplog.text
