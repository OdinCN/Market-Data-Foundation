"""Exercise the dedicated writer's timer gate through its launcher."""

import sys
from contextlib import nullcontext
from pathlib import Path
from threading import Event
from types import SimpleNamespace

import pytest

from market_data_foundation.canonical.model import ContractError


@pytest.fixture
def launcher(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "scripts"))
    from scripts import mdf_adopted_calendar_writer as command

    def settings(mode):
        monkeypatch.setattr(
            sys,
            "argv",
            [
                "mdf_adopted_calendar_writer.py",
                mode,
                "--state-file",
                "/fixture/state.json",
                "--timer-unit",
                "calendar.fixture.timer",
                "--service-unit",
                "calendar.fixture.service",
                "--dev-opt-in",
            ],
        )

    monkeypatch.setattr(command.httpx, "Client", lambda **kwargs: nullcontext(object()))
    return command, settings


@pytest.mark.parametrize(
    ("state", "substate", "can_run"),
    [
        ("active", "waiting", True),
        ("active", "running", True),
        ("inactive", "dead", False),
    ],
)
def test_periodic_requires_active_timer_even_when_binding_is_verified(
    launcher, monkeypatch, state, substate, can_run
):
    command, settings = launcher
    settings("periodic")
    calls = []

    def periodic():
        calls.append("periodic")
        return {"state": "PAUSED"}

    binding = SimpleNamespace(
        timer=lambda: SimpleNamespace(timer_state=state, timer_substate=substate),
        jobs=SimpleNamespace(run_periodic=periodic),
    )
    monkeypatch.setattr(
        command, "bind_adopted_calendar_writer", lambda *a, **kw: binding
    )
    if can_run:
        assert command.main() == 0
        assert calls == ["periodic"]
    else:
        with pytest.raises(ContractError, match="calendar_not_authorized"):
            command.main()
        assert calls == []


def test_manual_drain_and_http_authorization_stop_when_timer_becomes_inactive(
    launcher, monkeypatch
):
    command, settings = launcher
    settings("serve")
    timer = SimpleNamespace(timer_state="active", timer_substate="waiting")
    stop = Event()
    calls = []

    def tick(_timeout):
        if timer.timer_state == "active":
            timer.timer_state, timer.timer_substate = "inactive", "dead"
        else:
            stop.set()

    monkeypatch.setattr(
        command,
        "Event",
        lambda: SimpleNamespace(is_set=stop.is_set, set=stop.set, wait=tick),
    )
    worker = SimpleNamespace()

    def thread(*, target, **_kwargs):
        worker.drain = target
        worker.start = lambda: None
        worker.join = lambda: None
        worker.is_alive = lambda: True
        return worker

    monkeypatch.setattr(command, "Thread", thread)

    def bind(_state_file, *, worker_online, **_kwargs):
        return SimpleNamespace(
            timer=lambda: timer,
            worker_online=worker_online,
            jobs=SimpleNamespace(run_next=lambda: calls.append("manual")),
        )

    socket = SimpleNamespace()

    def exercise():
        binding = socket.app.state.calendar_write_binding
        assert binding.worker_online() is True
        worker.drain()
        assert binding.worker_online() is False

    socket.serve_forever = exercise
    monkeypatch.setattr(command, "bind_adopted_calendar_writer", bind)
    monkeypatch.setattr(command, "ThreadingHTTPServer", lambda *_: nullcontext(socket))
    assert command.main() == 0
    assert calls == ["manual"]
