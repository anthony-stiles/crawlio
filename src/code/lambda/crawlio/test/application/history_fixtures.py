from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace

import pytest
from crawlio.adapters.faults.crash_plan import PortCall, SimulatedCrash
from crawlio.application.ingest import DEFAULT_LEASE
from crawlio.application.ingest_work import IngestOutcome
from crawlio.domain.identity import ObjectVersion

from .fate_fixtures import REMOVED_FATE, SUPERSEDED_FATE, Fate, Scene, crashing
from .integrity_fixtures import (
    OTHER_DATA,
    OTHER_DATA_CHECKSUM,
    SHA256,
    notified,
)

REDELIVERY = "message-2"
HEADS_OF_A_FRESH_OBJECT = 2
STORED_SEQUENCER = "00000000000000AB"


@dataclass(frozen=True, slots=True)
class Aftermath:
    label: str
    versioned: bool
    change: Callable[[Scene], None]
    fate: Fate | None = None

    @property
    def readable(self) -> bool:
        return self.fate is None

    @property
    def required_fate(self) -> Fate:
        assert self.fate is not None

        return self.fate


def leave_untouched(_scene: Scene) -> None:
    return None


def overwrite(scene: Scene) -> None:
    scene.objects.put(scene.target.key, OTHER_DATA, OTHER_DATA_CHECKSUM)


def delete(scene: Scene) -> None:
    scene.objects.delete(scene.target.key)


def delete_the_version(scene: Scene) -> None:
    version_id = scene.target.version_id
    assert version_id is not None
    scene.objects.delete_version(scene.target.key, version_id)


UNCHANGED = Aftermath("unchanged", False, leave_untouched)
OVERWRITTEN = Aftermath("overwritten", False, overwrite, SUPERSEDED_FATE)
DELETED = Aftermath("deleted", False, delete, REMOVED_FATE)
VERSIONED_UNCHANGED = Aftermath("versioned-unchanged", True, leave_untouched)
AFTERMATHS = (
    UNCHANGED,
    OVERWRITTEN,
    DELETED,
    VERSIONED_UNCHANGED,
    Aftermath("versioned-overwritten", True, overwrite),
    Aftermath("versioned-delete-marker", True, delete),
    Aftermath("versioned-version-removed", True, delete_the_version, REMOVED_FATE),
)
READABLE_AFTERMATHS = tuple(case for case in AFTERMATHS if case.readable)
UNREADABLE_AFTERMATHS = tuple(case for case in AFTERMATHS if not case.readable)


def each_aftermath(
    *marks: pytest.MarkDecorator, among: Sequence[Aftermath] = AFTERMATHS
) -> pytest.MarkDecorator:
    return pytest.mark.parametrize(
        "aftermath",
        [pytest.param(case, id=case.label, marks=marks) for case in among],
    )


def stored_as(scene: Scene, sequencer: str | None) -> ObjectVersion:
    if sequencer is None:
        return scene.target
    scene.sequencing.assign(scene.target, sequencer)

    return scene.sequenced(scene.target)


def committed(
    aftermath: Aftermath, stored_sequencer: str | None = STORED_SEQUENCER
) -> Scene:
    scene = Scene.create(SHA256, versioned=aftermath.versioned)
    scene.notify_verbatim(notified(stored_as(scene, stored_sequencer)))
    aftermath.change(scene)

    return scene


def held_by_another_worker(
    aftermath: Aftermath, stored_sequencer: str | None = STORED_SEQUENCER
) -> Scene:
    scene = Scene.create(SHA256, versioned=aftermath.versioned)
    scene.lake.receipts.claim(stored_as(scene, stored_sequencer), DEFAULT_LEASE)
    aftermath.change(scene)

    return scene


def crashed_at(call: PortCall, aftermath: Aftermath) -> Scene:
    scene = Scene.create(SHA256, crashing(call), versioned=aftermath.versioned)
    with pytest.raises(SimulatedCrash):
        scene.notify(scene.target)
    scene.expire_leases()
    aftermath.change(scene)

    return scene


def redelivered_with(scene: Scene, sequencer: str | None) -> list[IngestOutcome]:
    notification = replace(notified(scene.target), sequencer=sequencer)

    return scene.notify_verbatim(notification, correlation_id=REDELIVERY)


@dataclass(frozen=True, slots=True)
class Storage:
    label: str
    build: Callable[[Aftermath, str | None], Scene]
    outcome_when_readable: IngestOutcome

    def outcome_after(self, aftermath: Aftermath) -> IngestOutcome:
        if aftermath.fate is None:
            return self.outcome_when_readable

        return aftermath.fate.outcome


STORAGES = (
    Storage("committed", committed, IngestOutcome.DUPLICATE),
    Storage("held", held_by_another_worker, IngestOutcome.BUSY),
)


def each_storage(
    among: Sequence[Aftermath] = (UNCHANGED, DELETED),
) -> pytest.MarkDecorator:
    return pytest.mark.parametrize(
        ("storage", "aftermath"),
        [
            pytest.param(storage, case, id=f"{storage.label}-{case.label}")
            for storage in STORAGES
            for case in among
        ],
    )
