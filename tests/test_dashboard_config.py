from unittest.mock import Mock

import pytest

from app import main
from app.web import DashboardConfigurationError, create_app, dashboard_credentials


def _configured() -> dict[str, str]:
    return {
        "WEB_ADMIN_USERNAME": "test-operator",
        "WEB_ADMIN_PASSWORD": "mock-only-Long-Value",
        "FLASK_SECRET_KEY": "fixture-signing-material-not-for-production",
    }


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("WEB_ADMIN_USERNAME", "   "),
        ("WEB_ADMIN_PASSWORD", ""),
        ("WEB_ADMIN_PASSWORD", "changeme"),
        ("FLASK_SECRET_KEY", ""),
        ("FLASK_SECRET_KEY", "dev-key-change-me"),
    ],
)
def test_placeholder_or_missing_dashboard_config_is_rejected(field, value):
    config = _configured()
    config[field] = value
    with pytest.raises(DashboardConfigurationError, match=field):
        create_app(config)


def test_dashboard_accepts_distinct_configured_values():
    config = _configured()
    assert dashboard_credentials(config) == tuple(config.values())


def test_dashboard_switch_off_does_not_create_app(monkeypatch):
    monkeypatch.setenv("WEB_DASHBOARD_ENABLED", "0")
    create = Mock()
    monkeypatch.setattr(main, "create_app", create)
    bot = Mock()
    main._run_dashboard_or_wait(bot)
    create.assert_not_called()
    bot.join.assert_called_once_with()


def test_dashboard_misconfiguration_preserves_signal_loop(monkeypatch):
    monkeypatch.setenv("WEB_DASHBOARD_ENABLED", "1")
    monkeypatch.setenv("WEB_ADMIN_PASSWORD", "")
    bot = Mock()
    main._run_dashboard_or_wait(bot)
    bot.join.assert_called_once_with()


def test_configured_dashboard_starts_listener(monkeypatch):
    monkeypatch.setenv("WEB_DASHBOARD_ENABLED", "1")
    app = Mock()
    monkeypatch.setattr(main, "create_app", lambda: app)
    bot = Mock()
    main._run_dashboard_or_wait(bot)
    app.run.assert_called_once_with(host="0.0.0.0", port=8420)
    bot.join.assert_not_called()
