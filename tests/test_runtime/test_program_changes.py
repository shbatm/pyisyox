"""Programs that changed, and programs the controller couldn't load."""

from __future__ import annotations

import pytest

from pyisyox.auth import LocalAuth
from pyisyox.client import parse_api_programs
from pyisyox.controller import Controller, ControllerNotConnectedError
from pyisyox.testing import make_controller, make_load_result, make_program_record


def _feed(controller: Controller, action: str, info: str) -> None:
    controller.feed_event_frame(
        f'<Event seqnum="1"><control>_1</control><action>{action}</action>'
        f"<node></node><eventInfo>{info}</eventInfo></Event>"
    )


def _controller() -> Controller:
    return make_controller(make_load_result(programs={"0001": make_program_record("0001", "Program")}))


def test_only_a_new_key_means_a_change() -> None:
    controller = _controller()
    calls: list[str] = []

    def _broken() -> None:
        raise RuntimeError

    controller.add_programs_changed_listener(_broken)
    unsubscribe = controller.add_programs_changed_listener(lambda: calls.append("changed"))

    # Sent on connect, repeated, empty.
    for key in ("5b73e8d1.9f50", "5b73e8d1.9f50", ""):
        _feed(controller, "2", key)
    assert not calls

    _feed(controller, "2", "861f9afd.a19")
    assert calls == ["changed"]

    unsubscribe()
    unsubscribe()
    _feed(controller, "2", "b1bfed6e.2311")
    assert calls == ["changed"]


def test_programs_changed_listener_needs_a_connection() -> None:
    with pytest.raises(ControllerNotConnectedError):
        Controller("https://eisy.local", LocalAuth("admin", "p")).add_programs_changed_listener(lambda: None)


def test_not_loaded_is_not_the_same_as_false() -> None:
    programs = parse_api_programs(
        [
            {"id": 1, "name": "Broken", "status": "notLoaded"},
            {"id": 2, "name": "False", "status": "false"},
        ]
    )
    assert (programs["0001"].loaded, programs["0001"].status) == (False, False)
    assert (programs["0002"].loaded, programs["0002"].status) == (True, False)


def test_events_update_loaded() -> None:
    controller = _controller()
    program = controller.programs["0001"]
    assert program.loaded
    _feed(controller, "0", "<id>1</id><s>F1</s>")
    assert not program.loaded
    _feed(controller, "0", "<id>1</id><nsr>261230 10:00:00 </nsr>")
    assert not program.loaded
    _feed(controller, "0", "<id>1</id><s>21</s>")
    assert program.loaded
    assert program.status
