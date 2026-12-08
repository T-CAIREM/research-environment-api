"""Optional broker settings of the Celery app."""

import pytest
from celery import Celery

from research_environment_api.background import app as background_app


@pytest.fixture
def celery():
    return Celery(broker="memory://")


def test_unset_leaves_the_broker_default(celery, monkeypatch):
    monkeypatch.delenv("CELERY_VISIBILITY_TIMEOUT_SECONDS", raising=False)
    before = dict(celery.conf.broker_transport_options or {})
    background_app._set_visibility_timeout(celery)
    assert dict(celery.conf.broker_transport_options or {}) == before
    assert "visibility_timeout" not in before


def test_visibility_timeout(celery, monkeypatch):
    monkeypatch.setenv("CELERY_VISIBILITY_TIMEOUT_SECONDS", " 18000 ")
    background_app._set_visibility_timeout(celery)
    assert celery.conf.broker_transport_options == {"visibility_timeout": 18000}


@pytest.mark.parametrize("value", ["0", "-5", "4h", "1.5"])
def test_invalid_value_is_ignored(celery, monkeypatch, value):
    monkeypatch.setenv("CELERY_VISIBILITY_TIMEOUT_SECONDS", value)
    background_app._set_visibility_timeout(celery)
    assert "visibility_timeout" not in dict(celery.conf.broker_transport_options or {})
