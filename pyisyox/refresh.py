"""Merge a fresh snapshot into the live registries.

Runtime handles (:class:`pyisyox.Node`, ...) and the event dispatcher hold on
to the record objects from the first load. A refresh therefore updates those
objects instead of replacing them.
"""

from __future__ import annotations

from dataclasses import dataclass, field, fields
from typing import TYPE_CHECKING, Any, Protocol, TypeVar

from pyisyox.schema.profile import ProfileMergeResult

if TYPE_CHECKING:
    from dataclasses import Field
    from typing import ClassVar


class _Record(Protocol):
    """Any of the mutable record dataclasses."""

    __dataclass_fields__: ClassVar[dict[str, Field[Any]]]


R = TypeVar("R", bound=_Record)

#: Field values per record, as they were before the fetch started.
RegistrySnapshot = dict[str, dict[str, Any]]


@dataclass(slots=True)
class RegistryChanges:
    """What a refresh did to one registry."""

    added: set[str] = field(default_factory=set)
    removed: set[str] = field(default_factory=set)
    #: Address of each changed record, with the names of the fields that differ.
    #: Live values count too, e.g. ``properties`` of a node.
    changed: dict[str, set[str]] = field(default_factory=dict)

    def __bool__(self) -> bool:
        """True if anything differed."""
        return bool(self.added or self.removed or self.changed)


@dataclass
class RefreshResult(ProfileMergeResult):
    """What a refresh changed: the profile and each registry.

    Parts that weren't refreshed are empty. Variables are listed by their
    ``{type}.{id}`` address, program folders under ``programs``.
    """

    nodes: RegistryChanges = field(default_factory=RegistryChanges)
    groups: RegistryChanges = field(default_factory=RegistryChanges)
    folders: RegistryChanges = field(default_factory=RegistryChanges)
    programs: RegistryChanges = field(default_factory=RegistryChanges)
    variables: RegistryChanges = field(default_factory=RegistryChanges)
    network_resources: RegistryChanges = field(default_factory=RegistryChanges)

    @property
    def profile_changed(self) -> bool:
        """True if a nodedef, editor or linkdef differed."""
        return super().changed

    @property
    def changed(self) -> bool:
        """True if anything differed."""
        return self.profile_changed or any(
            (
                self.nodes,
                self.groups,
                self.folders,
                self.programs,
                self.variables,
                self.network_resources,
            )
        )


def snapshot(registry: dict[str, R]) -> RegistrySnapshot:
    """Remember the current field values. Take it before fetching."""
    return {
        key: {
            f.name: dict(value) if isinstance(value := getattr(record, f.name), dict) else value
            for f in fields(record)
        }
        for key, record in registry.items()
    }


def merge_registry(live: dict[str, R], fresh: dict[str, R], before: RegistrySnapshot) -> RegistryChanges:
    """Bring ``live`` in line with ``fresh`` without replacing its records.

    ``before`` is the :func:`snapshot` from before the fetch. Anything that
    changed since then came from an event and is newer than ``fresh``, so it
    is kept.
    """
    changes = RegistryChanges()
    merged: dict[str, R] = {}
    for key, new in fresh.items():
        record = live.get(key)
        if record is None:
            changes.added.add(key)
            merged[key] = new
            continue
        merged[key] = record
        old = before.get(key)
        differing = set()
        for name in (f.name for f in fields(record)):
            current = getattr(record, name)
            value = getattr(new, name)
            if old is not None:
                value = _newest(old[name], current, value)
            if value != current:
                setattr(record, name, value)
                differing.add(name)
        if differing:
            changes.changed[key] = differing
    for key, record in live.items():
        if key in fresh:
            continue
        if key in before:
            changes.removed.add(key)
        else:  # created while fetching
            merged[key] = record
    live.clear()
    live.update(merged)
    return changes


def _newest(old: Any, current: Any, fresh: Any) -> Any:
    """Pick ``current`` where it changed after ``old``, else ``fresh``."""
    if isinstance(current, dict):
        return fresh | {key: value for key, value in current.items() if old.get(key) is not value}
    return fresh if current == old else current
