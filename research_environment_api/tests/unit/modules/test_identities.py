"""One rule for comparing user identities (identities.same_identity)."""

import pytest

from research_environment_api.modules import identities

ORG = "example.org"  # the organisation domain in the unit tests


@pytest.mark.parametrize(
    "value, key",
    [
        ("jane@example.org", "jane"),
        (" Jane@Example.ORG ", "jane"),
        ("jane", "jane"),
        (" JANE ", "jane"),
        ("jane@other.example", "jane@other.example"),
        ("Jane@Other.Example", "jane@other.example"),
        ("", ""),
        (None, ""),
    ],
)
def test_identity_key(mock_config, value, key):
    assert identities.organization_domain() == ORG
    assert identities.identity_key(value) == key


@pytest.mark.parametrize(
    "a, b, same",
    [
        ("jane@example.org", "jane", True),  # address vs owner label
        ("JANE@EXAMPLE.ORG", "jane", True),
        ("jane@example.org", " Jane@Example.org ", True),
        ("jane@other.example", "jane", False),  # other domain vs label
        ("jane@other.example", "jane@example.org", False),
        ("jane@other.example", "JANE@other.example", True),
        ("jane.doe@example.org", "jane", False),
        ("", "", False),
        (None, None, False),
        ("@example.org", "", False),
    ],
)
def test_same_identity(mock_config, a, b, same):
    assert identities.same_identity(a, b) is same
    assert identities.same_identity(b, a) is same


@pytest.mark.parametrize(
    "value, key",
    [
        ("jane@example.org", "jane"),
        (" Jane@Example.ORG ", "jane"),
        ("jane@other.example", "jane@other.example"),
        ("jane", ""),  # a label names nobody as the acting user
        (" JANE ", ""),
        ("@example.org", ""),
        ("", ""),
        (None, ""),
    ],
)
def test_acting_identity_key(mock_config, value, key):
    assert identities.acting_identity_key(value) == key


def test_iam_member_identity():
    assert identities.iam_member_identity("user:jane@example.org") == "jane@example.org"
    assert identities.iam_member_identity("group:team@example.org") == ""
    assert identities.iam_member_identity("serviceAccount:sa@x.iam") == ""


def test_domain_without_the_application_config(monkeypatch, mocker):
    from research_environment_api.modules.app import app

    mocker.patch.object(type(app), "config", property(lambda self: 1 / 0))
    monkeypatch.setenv("ORGANIZATION_DOMAIN", "Org.Example")
    assert identities.organization_domain() == "org.example"
    assert identities.identity_key("jane@org.example") == "jane"
