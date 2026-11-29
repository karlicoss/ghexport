from __future__ import annotations

from collections import Counter
from collections.abc import Iterator, Sequence
from concurrent.futures import Executor
from pathlib import Path

import hpikit.cli.dal as cli
import koncurrent
from hpikit.json import Json, loads
from hpikit.paths import as_paths
from kloggy import get_logger
from kloggy.progress import progress

logger = get_logger(__name__)


def _process_path(path: Path) -> list[Json]:
    """
    Helper function to process one file -- needs to be on the top level in case ProcessPoolExecutor is used.
    """
    j = loads(path.read_bytes())
    # in old format we just dumped the list of events directly
    items = j if isinstance(j, list) else j['events']

    # by default they come in descending order
    return sorted(items, key=lambda e: e['id'])


def _changed_fields(*, old: Json, new: Json, prefix: str = '') -> Iterator[str]:
    for key in sorted(old.keys() | new.keys()):
        field = f'{prefix}.{key}' if prefix != '' else key
        if key not in old or key not in new:
            yield field
        elif old[key] != new[key]:
            if isinstance(old[key], dict) and isinstance(new[key], dict):
                yield from _changed_fields(old=old[key], new=new[key], prefix=field)
            else:
                yield field


# These never change for a given event.
# A difference means two events share an id or the data is broken,
#   rather than GitHub refreshing the issue/PR state embedded in the payload.
# Ids rather than names, since a renamed repo or user changes repo.name and actor.login too, which is harmless.
_IDENTITY_FIELDS = ('type', 'created_at', 'actor.id', 'repo.id')


def _identity_fields(changed: Sequence[str]) -> list[str]:
    # a changed field can be a parent of an identity field, e.g. 'actor' when it's missing in one of the versions
    return [i for i in _IDENTITY_FIELDS if any(i == f or i.startswith(f'{f}.') for f in changed)]


# TODO expose subscriptions, falling back to watched for old exports.
# todo move DAL bits from hpi?
class DAL:
    """
    Github only seems to give away last 300 events via the API, so we need to merge them
    """

    def __init__(self, sources: Sequence[Path | str]) -> None:
        self.sources = as_paths(sources)

        # where to parse the files -- None means koncurrent's shared default, serial unless configured otherwise
        # set these before iterating to override, e.g. dal.executor = ThreadPoolExecutor(4)
        self.executor: Executor | None = None
        self.buffersize: int | None = None  # None: twice the executor's number of workers, or 1 when running serially

    # Yield file-loading errors so later sources can still be processed.
    def _raw(self) -> Iterator[tuple[Path, list[Json] | Exception]]:
        with koncurrent.map_results(
            _process_path, self.sources, executor=self.executor, buffersize=self.buffersize
        ) as results:
            # Track results as they are consumed, so queued executor work doesn't advance the bar prematurely.
            # Log each path before waiting for its result, including before parsing in serial mode.
            files = progress(self.sources, logger=logger, unit='files')
            for path, result in zip(files, results, strict=True):
                if isinstance(result, Exception):
                    result.add_note(f'^ while processing {path}')
                yield path, result

    def events(self) -> Iterator[Json | Exception]:
        emitted: dict[str, Json] = {}
        changed: dict[str, set[str]] = {}  # event id -> fields that differed from the first version seen
        broken: set[str] = set()  # event ids we already yielded an identity mismatch error for
        for path, group in self._raw():
            if isinstance(group, Exception):
                yield group
                continue
            # todo maybe info level should be a bit smarter? e.g. log that we're processing every few seconds or something, at least in interactive mode?
            before = len(emitted)

            for e in group:
                eid = e['id']
                prev = emitted.get(eid)
                if prev is None:
                    emitted[eid] = e
                    yield e
                elif prev != e:
                    # never actually encountered this, so just a warning..
                    # ^ historical note: since about 2025-10 GitHub refreshes the issue/PR state embedded in old events,
                    #   so payload mismatches are expected now and only summarised at the end.
                    # Identity mismatches have never happened (as of 2026-11), and the later version is dropped, so they are errors.
                    fields = list(_changed_fields(old=prev, new=e))
                    identity = _identity_fields(fields)
                    if len(identity) > 0 and eid not in broken:
                        broken.add(eid)
                        yield RuntimeError(
                            f'{path}: event {eid} differs from its first version in {", ".join(identity)}'
                        )
                    # only the first 3 levels, otherwise e.g. a single milestone swap lists every payload.issue.milestone.creator.* field
                    changed.setdefault(eid, set()).update('.'.join(f.split('.')[:3]) for f in fields)
                    logger.debug('%s: event %s differs in %s: %r vs %r', path, eid, ', '.join(fields), prev, e)

            after = len(emitted)

            logger.debug(f'{path}: added {after - before} out of {len(group)} events')
            # TODO how to configure logger via hpi?
            # TODO merging by id could be sort of generic

        if len(changed) > 0:
            # counts events rather than occurrences, so the line doesn't grow as exports pile up
            counts = Counter(f for fields in changed.values() for f in fields)
            # ties sorted by name, so the line is the same every run
            top = sorted(counts.items(), key=lambda fn: (-fn[1], fn[0]))[:10]
            most_changed = ', '.join(f'{f} ({n})' for f, n in top)
            logger.info('%d events differ between exports; most changed fields: %s', len(changed), most_changed)


def demo(dal: DAL) -> None:
    from collections import Counter
    from pprint import pprint

    print("Your events:")
    c: Counter[str] = Counter()
    for event in dal.events():
        if isinstance(event, Exception):
            logger.error(event, exc_info=event)
            continue
        c[event['type']] += 1
    pprint(c)


if __name__ == '__main__':
    cli.main(DAL=DAL, demo=demo)
