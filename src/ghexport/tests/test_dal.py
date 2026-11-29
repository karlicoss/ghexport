import json
import logging
from pathlib import Path

import pytest
from hpikit.json import Json

from ..dal import DAL


def test_events_continue_after_bad_file(tmp_path: Path) -> None:
    first = tmp_path / 'first.json'
    first.write_text(json.dumps([{'id': '2'}, {'id': '1'}]))
    broken = tmp_path / 'broken.json'
    broken.write_text('{')
    last = tmp_path / 'last.json'
    last.write_text(json.dumps({'events': [{'id': '3'}, {'id': '2'}]}))

    [one, two, error, three] = DAL([first, broken, last]).events()
    assert isinstance(error, Exception)
    assert [one, two, three] == [{'id': '1'}, {'id': '2'}, {'id': '3'}]


def _write(tmp_path: Path, snapshots: list[list[Json]]) -> list[Path]:
    paths = []
    for index, events in enumerate(snapshots):
        path = tmp_path / f'{index}.json'
        path.write_text(json.dumps(events))
        paths.append(path)
    return paths


def test_refreshed_payloads_are_summarised(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    first: Json = {'id': '1', 'payload': {'issue': {'comments': 1, 'milestone': {'creator': {'login': 'alice'}}}}}
    refreshed: Json = {
        'id': '1',
        'payload': {'issue': {'comments': 2, 'state': 'closed', 'milestone': {'creator': {'login': 'bob'}}}},
    }
    other: Json = {'id': '2', 'payload': {'issue': {'comments': 1}}}
    other_refreshed: Json = {'id': '2', 'payload': {'issue': {'comments': 5}}}
    # event 1 differs in two files, but is counted once
    paths = _write(tmp_path, [[first, other], [refreshed, other], [refreshed, other_refreshed]])

    with caplog.at_level(logging.INFO, logger='ghexport.dal'):
        assert list(DAL(paths).events()) == [first, other]

    assert [r for r in caplog.records if r.levelno >= logging.WARNING] == []
    # milestone.creator.login is cut to 3 levels
    summary = '2 events differ between exports; most changed fields: payload.issue.comments (2), payload.issue.milestone (1), payload.issue.state (1)'
    assert summary in caplog.messages


def test_identity_mismatch_is_an_error(tmp_path: Path) -> None:
    first: Json = {'id': '1', 'type': 'IssuesEvent', 'actor': {'id': 1}}
    collision: Json = {'id': '1', 'type': 'PushEvent', 'actor': {'id': 2}}
    second: Json = {'id': '2', 'actor': {'id': 1}}
    second_without_actor: Json = {'id': '2'}
    third: Json = {'id': '3', 'actor': {'id': 1, 'login': 'alice'}, 'repo': {'id': 10, 'name': 'alice/repo'}}
    third_renamed: Json = {'id': '3', 'actor': {'id': 1, 'login': 'alice2'}, 'repo': {'id': 10, 'name': 'alice2/repo'}}
    paths = _write(
        tmp_path,
        [
            [first, second, third],
            [collision, second_without_actor, third_renamed],
            # the same mismatches again don't give more errors
            [collision, second_without_actor, third_renamed],
        ],
    )

    # the rename of event 3 isn't an error
    [one, two, three, error_one, error_two] = DAL(paths).events()
    assert [one, two, three] == [first, second, third]
    assert isinstance(error_one, RuntimeError)
    assert str(error_one) == f'{paths[1]}: event 1 differs from its first version in type, actor.id'
    assert isinstance(error_two, RuntimeError)
    assert str(error_two) == f'{paths[1]}: event 2 differs from its first version in actor.id'
