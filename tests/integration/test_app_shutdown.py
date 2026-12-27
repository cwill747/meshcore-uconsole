"""Closing the app keeps the messages that came in last."""

from __future__ import annotations

from types import SimpleNamespace

from meshcore_console import app


def test_the_last_messages_are_stored_on_exit(monkeypatch) -> None:
    calls: list[str] = []
    batches = [["dm"], ["disconnected"]]

    def poll_events() -> list[str]:
        calls.append("poll")
        return batches.pop(0) if batches else []

    service = SimpleNamespace(
        disconnect=lambda: calls.append("disconnect"), poll_events=poll_events
    )
    base = SimpleNamespace(do_shutdown=lambda _app: calls.append("shutdown"))
    shutdown = app.MeshcoreApplication.__dict__["do_shutdown"]
    monkeypatch.setattr(app, "Adw", SimpleNamespace(Application=base))
    shutdown(SimpleNamespace(service=service))
    assert calls == ["disconnect", "poll", "poll", "poll", "shutdown"]
