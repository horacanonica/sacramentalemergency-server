from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

from app.rotation import RotationManager


def test_stale_dashboard_manager_does_not_clobber_signal_update(priests_config, state_path):
    signal = RotationManager(priests_config, state_path)
    dashboard = RotationManager(priests_config, state_path)

    signal.set_notifications_muted("fr_martin", True, "fixture-signal")
    # No explicit reload: this manager still holds the earlier state.
    dashboard.set_manual_disable("fr_bugnini", True, "fixture-dashboard")

    changed = RotationManager(priests_config, state_path)
    priests = {p["id"]: p for p in changed.current_order()}
    assert priests["fr_martin"]["notifications_muted"] is True
    assert priests["fr_bugnini"]["manual_disabled"] is True
    assert {row["triggered_by"] for row in changed.history()} >= {
        "fixture-signal", "fixture-dashboard",
    }


def test_two_workers_can_update_without_losing_distinct_pending_prompts(priests_config, state_path):
    first = RotationManager(priests_config, state_path)
    second = RotationManager(priests_config, state_path)
    start = Barrier(2, timeout=5)

    def update(manager, priest):
        start.wait()
        manager.set_pending_confirmation(priest, {"type": "fixture"})

    with ThreadPoolExecutor(max_workers=2) as pool:
        a = pool.submit(update, first, "fr_martin")
        b = pool.submit(update, second, "fr_bugnini")
        a.result(timeout=10)
        b.result(timeout=10)

    saved = RotationManager(priests_config, state_path)
    assert set(saved.all_pending_confirmations()) == {"fr_martin", "fr_bugnini"}
