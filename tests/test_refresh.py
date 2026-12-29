"""Refreshing must update the live records, not replace them."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import Any

import pytest

from pyisyox.client import LoadResult, NodePropertyValue, NodeTree
from pyisyox.controller import Controller
from pyisyox.testing import (
    make_controller,
    make_folder_record,
    make_group_record,
    make_load_result,
    make_network_resource_record,
    make_node_record,
    make_program_folder_record,
    make_program_record,
    make_variable_record,
)

NODE = "11 22 33 1"
OTHER = "44 55 66 1"
SCENE = "12345"


def _load_result(**overrides: Any) -> LoadResult:
    parts: dict[str, Any] = {
        "nodes": {NODE: make_node_record(NODE, "Lamp"), OTHER: make_node_record(OTHER, "Fan")},
        "groups": {SCENE: make_group_record(SCENE, "Scene", member_addresses=(NODE,))},
        "folders": {"77": make_folder_record("77", "Folder")},
        "programs": {"0001": make_program_record("0001", "Program")},
        "program_folders": {"0002": make_program_folder_record("0002", "Programs")},
        "variables": {"1": {"5": make_variable_record("1", "5", "Integer")}, "2": {}},
        "network_resources": {"3": make_network_resource_record("3", "Resource")},
    }
    return make_load_result(**(parts | overrides))


def _serve(
    controller: Controller,
    monkeypatch: pytest.MonkeyPatch,
    fresh: LoadResult,
    during: Callable[[], None] | None = None,
) -> None:
    """Answer the next reads with ``fresh``. ``during`` runs before they return."""

    async def _load(_config: object) -> LoadResult:
        if during is not None:
            during()
        return fresh

    async def _node_tree(_profile: object) -> NodeTree:
        if during is not None:
            during()
        return NodeTree(
            fresh.nodes, fresh.groups, fresh.folders, fresh.root_name, fresh.group_links_available
        )

    async def _programs() -> tuple[dict, list]:
        if during is not None:
            during()
        return fresh.programs, fresh.triggers

    async def _variables(type_id: str) -> dict:
        if during is not None:
            during()
        return fresh.variables[type_id]

    monkeypatch.setattr(controller._client, "load", _load)
    monkeypatch.setattr(controller._client, "get_node_tree", _node_tree)
    monkeypatch.setattr(controller._client, "get_programs", _programs)
    monkeypatch.setattr(controller._client, "get_variables_type", _variables)


def _feed(controller: Controller, control: str, action: str, node: str = "", info: str = "") -> None:
    controller.feed_event_frame(
        f'<Event seqnum="1"><control>{control}</control><action uom="100">{action}</action>'
        f"<node>{node}</node><eventInfo>{info}</eventInfo></Event>"
    )


def _status(controller: Controller, value: str, node: str = NODE) -> None:
    _feed(controller, "ST", value, node)


def _variable(controller: Controller, value: int) -> None:
    _feed(controller, "_1", "6", info=f'<var type="1" id="5"><val>{value}</val></var>')


def _program(controller: Controller, flag: str) -> None:
    _feed(controller, "_1", "0", info=f"<id>1</id><{flag}/><s>21</s>")


@pytest.mark.asyncio
async def test_handles_from_before_a_refresh_stay_live(monkeypatch: pytest.MonkeyPatch) -> None:
    controller = make_controller(_load_result())
    node = controller.nodes[NODE]
    group = controller.groups[SCENE]
    program = controller.programs["0001"]
    variable = controller.variables["1"]["5"]
    folder = controller.folders["77"]
    program_folder = controller.program_folders["0002"]
    resource = controller.network_resources["3"]
    _serve(
        controller,
        monkeypatch,
        _load_result(
            nodes={NODE: make_node_record(NODE, "New lamp"), OTHER: make_node_record(OTHER, "Fan")},
            groups={SCENE: make_group_record(SCENE, "New scene", member_addresses=(NODE, OTHER))},
            folders={"77": make_folder_record("77", "New folder")},
            programs={"0001": make_program_record("0001", "New program")},
            program_folders={"0002": make_program_folder_record("0002", "New programs")},
            variables={"1": {"5": make_variable_record("1", "5", "New integer")}, "2": {}},
            network_resources={"3": make_network_resource_record("3", "New resource")},
        ),
    )

    await controller.refresh()

    assert [handle.name for handle in (node, group, folder, program, program_folder, variable, resource)] == [
        "New lamp",
        "New scene",
        "New folder",
        "New program",
        "New programs",
        "New integer",
        "New resource",
    ]
    assert group.member_addresses == (NODE, OTHER)

    _status(controller, "255")
    _variable(controller, 42)
    _program(controller, "off")

    for handle in (node, controller.nodes[NODE]):
        assert handle._record.properties["ST"].value == "255"
    for handle in (variable, controller.variables["1"]["5"]):
        assert handle.value == 42
    for handle in (program, controller.programs["0001"]):
        assert handle.enabled is False
    assert group.group_any_on
    assert not group.group_all_on


@pytest.mark.asyncio
async def test_refresh_reports_what_changed(monkeypatch: pytest.MonkeyPatch) -> None:
    controller = make_controller(_load_result())
    _serve(
        controller,
        monkeypatch,
        _load_result(
            nodes={
                NODE: make_node_record(NODE, "Lamp", status_value="255"),
                "new": make_node_record("new", "New"),
            },
            groups={SCENE: make_group_record(SCENE, "Scene", member_addresses=("new",))},
            variables={"1": {}, "2": {"5": make_variable_record("2", "5", "State")}},
        ),
    )

    result = await controller.refresh()

    assert result.changed
    assert not result.profile_changed
    assert result.nodes.added == {"new"}
    assert result.nodes.removed == {OTHER}
    assert result.nodes.changed == {NODE: {"properties"}}
    assert result.groups.changed == {SCENE: {"member_addresses"}}
    assert result.variables.added == {"2.5"}
    assert result.variables.removed == {"1.5"}
    assert not result.programs
    assert not result.folders
    assert not result.network_resources
    assert list(controller.nodes) == [NODE, "new"]


@pytest.mark.asyncio
async def test_refresh_without_changes(monkeypatch: pytest.MonkeyPatch) -> None:
    controller = make_controller(_load_result())
    _serve(controller, monkeypatch, _load_result())
    assert not (await controller.refresh()).changed


@pytest.mark.asyncio
async def test_events_during_a_refresh_win(monkeypatch: pytest.MonkeyPatch) -> None:
    """The answer can be older than an event that arrived meanwhile."""
    controller = make_controller(_load_result())

    def _events() -> None:
        _status(controller, "255")
        _variable(controller, 42)
        _program(controller, "off")

    fresh = _load_result()
    fresh.nodes[NODE].properties["RR"] = NodePropertyValue("RR", "28")
    _serve(controller, monkeypatch, fresh, during=_events)

    await controller.refresh()

    assert controller._loaded is not None
    properties = controller._loaded.nodes[NODE].properties
    assert properties["ST"].value == "255"
    assert properties["RR"].value == "28"
    assert controller.variables["1"]["5"].value == 42
    assert controller.programs["0001"].enabled is False


@pytest.mark.asyncio
async def test_record_created_during_a_refresh_is_kept(monkeypatch: pytest.MonkeyPatch) -> None:
    controller = make_controller(_load_result())

    def _create() -> None:
        assert controller._loaded is not None
        controller._loaded.variables["1"]["6"] = make_variable_record("1", "6", "Created")

    _serve(controller, monkeypatch, _load_result(), during=_create)
    await controller.refresh_variables(1)
    assert list(controller.variables["1"]) == ["5", "6"]


@pytest.mark.asyncio
async def test_scene_events_follow_new_members(monkeypatch: pytest.MonkeyPatch) -> None:
    controller = make_controller(_load_result())
    seen: list[str] = []
    controller.add_event_listener(lambda event: seen.append(event.node_address))
    _serve(
        controller,
        monkeypatch,
        _load_result(groups={SCENE: make_group_record(SCENE, "Scene", member_addresses=(OTHER,))}),
    )

    result = await controller.refresh_nodes()
    _status(controller, "255", OTHER)
    _status(controller, "255", NODE)

    assert result.groups.changed == {SCENE: {"member_addresses"}}
    assert seen == [OTHER, SCENE, NODE]


@pytest.mark.parametrize("links_available", [True, False])
@pytest.mark.asyncio
async def test_scene_targets_survive_missing_links(
    monkeypatch: pytest.MonkeyPatch, links_available: bool
) -> None:
    """A failed read of the scene links says nothing about the scenes."""
    loaded = _load_result()
    loaded.groups[SCENE].member_intents = {NODE: "discard"}
    loaded.groups[SCENE].targets_resolved = True
    controller = make_controller(loaded)
    fresh = _load_result()
    fresh.group_links_available = links_available
    _serve(controller, monkeypatch, fresh)

    await controller.refresh_nodes()

    assert controller.groups[SCENE].has_state_target is links_available


@pytest.mark.asyncio
async def test_scene_handle_follows_dimmable_members(monkeypatch: pytest.MonkeyPatch) -> None:
    relay = make_node_record(OTHER, "Fan", nodedef_id="RelayLampSwitch")
    nodes = {NODE: make_node_record(NODE, "Lamp"), OTHER: relay}
    controller = make_controller(
        _load_result(nodes=nodes, groups={SCENE: make_group_record(SCENE, "S", member_addresses=(OTHER,))})
    )
    group = controller.groups[SCENE]
    assert not group.has_dimmable_members
    _serve(controller, monkeypatch, _load_result(nodes=nodes))
    await controller.refresh_nodes()
    assert group.has_dimmable_members


@pytest.mark.asyncio
async def test_node_handle_follows_a_new_type(monkeypatch: pytest.MonkeyPatch) -> None:
    controller = make_controller(_load_result())
    node = controller.nodes[NODE]
    before = node.nodedef
    _serve(
        controller,
        monkeypatch,
        _load_result(nodes={NODE: make_node_record(NODE, "Lamp", nodedef_id="RelayLampSwitch")}),
    )
    await controller.refresh_nodes()
    assert node.nodedef is not None
    assert node.nodedef.id == "RelayLampSwitch"
    assert node.nodedef is not before


@pytest.mark.asyncio
async def test_refresh_programs(monkeypatch: pytest.MonkeyPatch) -> None:
    controller = make_controller(_load_result())
    program = controller.programs["0001"]
    fresh = _load_result(
        programs={
            "0001": make_program_record("0001", "Renamed"),
            "0009": make_program_record("0009", "New"),
        },
        nodes={},
    )
    fresh.triggers = [{"id": 1}]
    _serve(controller, monkeypatch, fresh)

    result = await controller.refresh_programs()

    assert program.name == "Renamed"
    assert result.programs.added == {"0009"}
    assert result.programs.changed == {"0001": {"name"}}
    assert controller.triggers == [{"id": 1}]
    assert NODE in controller.nodes


@pytest.mark.asyncio
async def test_failed_refresh_changes_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    controller = make_controller(_load_result())

    async def _fail(_config: object) -> LoadResult:
        raise TimeoutError

    monkeypatch.setattr(controller._client, "load", _fail)
    with pytest.raises(TimeoutError):
        await controller.refresh()
    assert controller.nodes[NODE].name == "Lamp"


@pytest.mark.asyncio
async def test_refreshes_run_one_at_a_time(monkeypatch: pytest.MonkeyPatch) -> None:
    controller = make_controller(_load_result())
    running = most = 0

    async def _load(_config: object) -> LoadResult:
        nonlocal running, most
        running += 1
        most = max(most, running)
        await asyncio.sleep(0)
        running -= 1
        return _load_result()

    monkeypatch.setattr(controller._client, "load", _load)
    await asyncio.gather(controller.refresh(), controller.refresh())
    assert most == 1
