"""Offline exchange notifications into the existing stock weekly publisher.

Each directory is a private, single-writer evidence stream. The source
classification and bytes are supplied by the caller; paths in proofs are
metadata, never filesystem instructions. This is not a provider or scheduler.
"""

import fcntl
import json
import os
from datetime import UTC, date, datetime, timedelta
from hashlib import file_digest
from pathlib import Path
from tempfile import NamedTemporaryFile

from psycopg.rows import dict_row

from market_data_foundation.canonical.model import digest, require
from market_data_foundation.historical.tdx_p0_jobs import atomic
from market_data_foundation.historical.tdx_p0_source import encoded, sync_directory
from market_data_foundation.historical.tdx_stock_exchange_status import (
    ExchangeStatus,
    bind_stock_status,
)
from market_data_foundation.historical.tdx_stock_status_updates import (
    apply_status_batch,
)
from market_data_foundation.storage import tdx_kline_visibility
from market_data_foundation.storage.tdx_p0 import P0_SCHEMA
from market_data_foundation.storage.tdx_stock_weekly_derived import (
    FAMILY,
    StockWeeklyProjector,
    _version,
)
from market_data_foundation.storage.tdx_stock_weekly_proof import persistent_namespace

_CONFLICT = "tdx_stock_status_stream_conflict"
_UNPROVEN = "tdx_stock_status_week_unproven"


def _proofs(changes):
    return {
        proof["sha256"].lower(): proof["path"]
        for change in changes
        for proof in (change["evidence"], *change.get("extras", ()))
    }


def _verify(path, sha):
    require(path.is_file(follow_symlinks=False), _CONFLICT)
    with path.open("rb") as stream:
        require(file_digest(stream, "sha256").hexdigest() == sha, _CONFLICT)


def _retain(path, raw):
    """Expose only verified complete bytes, never replace an existing name."""
    if not path.exists(follow_symlinks=False):
        with NamedTemporaryFile(dir=path.parent) as stage:
            require(stage.write(raw) == len(raw), _CONFLICT)
            stage.flush()
            os.fsync(stage.fileno())
            _verify(Path(stage.name), path.stem)
            try:
                os.link(stage.name, path)
            except FileExistsError:
                pass  # A competing file must pass the same check below.
    _verify(path, path.stem)


def _verify_prefix(directory, update, entries, *, include_current):
    """Check completed local history, not later batches or the external base."""
    seen = set()
    batches = json.loads(update.raw)["batches"]
    sha = update.sha256
    if not include_current:
        # A new or interrupted batch may still need to retain its own files.
        sha = batches.pop()["parent"]
    external = False
    for batch in reversed(batches):
        entry = entries.get(batch["batch_id"])
        if entry is None:
            external = True
            continue
        # Only a contiguous leading history may be external. An earlier
        # local receipt proves a missing registration is a journal gap.
        require(not external and entry["sha256"] == sha, _CONFLICT)
        _verify(directory / (sha + ".json"), sha)
        for source in _proofs(batch["changes"]):
            if source not in seen:
                _verify(directory / (source + ".source"), source)
                seen.add(source)
        sha = batch["parent"]


def _plan(projector, cur, raw, update, stamp):
    """Compare *selected* generations in one snapshot, never drain unrelated work."""
    before, after = ExchangeStatus(raw, stamp), ExchangeStatus(update.raw, stamp)
    weeks = cur.execute(
        """SELECT DISTINCT week_start
           FROM mdf_tdx_daily.stock_derived_weekly_generation
           WHERE source_cutoff <= %s
             AND mdf_tdx_daily.kline_visible_at('stock-derived-weekly',version,NULL)
                 <= %s ORDER BY week_start""",
        (stamp, stamp),
    ).fetchall()
    result = {}
    for row in weeks:
        week = row["week_start"]
        # A changed delisting endpoint can change a later listing episode
        # *outside* the raw event difference. Include every retained week.
        days = tuple(week + timedelta(days=n) for n in range(7))
        if before.visibility_key(days) == after.visibility_key(days):
            continue
        conn = cur.connection
        context = projector._context(
            week, stamp, None, with_members=False, connection=conn
        )
        require(context is not None, _UNPROVEN)
        scope, _, sessions, _ = context
        if before.visibility_key(sessions) == after.visibility_key(sessions):
            continue
        selections = []
        for data, sha in ((raw, before.sha256), (update.raw, update.sha256)):
            memo = {}
            with bind_stock_status(data, expected_sha256=sha):
                selected = projector._selected_generation(
                    conn,
                    cur,
                    week,
                    stamp,
                    context,
                    allow_roster_reuse=True,
                    memo=memo,
                )
            require(not memo.get("unbound_gap"), _UNPROVEN)
            selections.append(selected)
        prior, revised = selections
        # An already unavailable week or different roster is not attributed
        # to this correction. Leave it for independent investigation.
        require(
            prior and prior["scope"] == scope and prior.get("exchange_binding"),
            _UNPROVEN,
        )
        if revised is None:
            require(memo.get("status_change"), _UNPROVEN)
            result[week.isoformat()] = _version(
                [FAMILY, week.isoformat(), scope, stamp.isoformat()]
            )
        else:
            require(revised["version"] == prior["version"], _UNPROVEN)
    return result


def _recover(store, version, stamp, sha):
    """Discover a committed original before considering another writer call."""
    with store.connector() as conn:
        with conn.transaction():
            row = conn.execute(
                """SELECT scope - '_exchange',source_cutoff,
                          scope->'_exchange'->>'sha256'
                   FROM mdf_tdx_daily.stock_derived_weekly_generation
                   WHERE version=%s""",
                (version,),
            ).fetchone()
        if row is None:
            return None
        scope, cutoff, binding = row
        require(cutoff == stamp and binding == sha, _CONFLICT)
        proof = tdx_kline_visibility.seal(conn, P0_SCHEMA, FAMILY, version)
        require(proof is not None, _UNPROVEN)
        return dict(
            version=version, scope=scope, source_cutoff=stamp, published_at=proof[0]
        )


def _receipt(entry, path, replayed):
    require(
        entry["plan"] == {w: v["version"] for w, v in entry["results"].items()},
        _CONFLICT,
    )
    stamp = datetime.fromisoformat(entry["published_at"])
    return dict(
        path=path,
        sha256=entry["sha256"],
        published_at=stamp,
        replayed=replayed,
        weeks={
            week: dict(
                value,
                source_cutoff=stamp,
                published_at=datetime.fromisoformat(value["published_at"]),
            )
            for week, value in entry["results"].items()
        },
    )


def publish_stock_status(
    store, *, directory, raw, expected_sha256, batch_id, changes, sources, sessions
):
    """Publish classified source revisions and refresh stale default weeks.

    Pass the immutable parent bytes plus their pinned digest. On interruption,
    retry the *same* batch with its original parent and inputs. Only a completed
    receipt can advance the stream. Bind its path and digest together for
    subsequent reads, or use bind_stock_status in a caller-local context.
    """
    require(isinstance(expected_sha256, str), _CONFLICT)
    expected_sha256 = expected_sha256.lower()
    directory = Path(directory)
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    journal = directory / "journal.json"
    projector = StockWeeklyProjector(store)
    days = tuple(sessions)
    require(isinstance(batch_id, str) and batch_id.strip(), _CONFLICT)
    with (directory / "writer.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        state = (
            json.loads(journal.read_bytes())
            if journal.exists()
            else dict(head=expected_sha256, batches={}, pending=None)
        )
        previous = state["batches"].get(batch_id)
        require(state["pending"] in (None, batch_id), _CONFLICT)
        require(
            expected_sha256 == (previous["parent"] if previous else state["head"]),
            _CONFLICT,
        )
        with (
            store.connector() as conn,
            conn.transaction(),
            conn.cursor(row_factory=dict_row) as cur,
        ):
            cur.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
            now = (
                cur.execute("SELECT transaction_timestamp() AS now")
                .fetchone()["now"]
                .astimezone(UTC)
            )
            issuer = persistent_namespace(cur, {})
            require(issuer is not None, _UNPROVEN)
            stream = digest(encoded([issuer, store._calendar_table]))
            require(state.setdefault("stream", stream) == stream, _CONFLICT)
            stamp = (
                datetime.fromisoformat(previous["published_at"]) if previous else now
            )
            require(stamp <= now, _CONFLICT)
            update = apply_status_batch(
                raw,
                expected_sha256=expected_sha256,
                batch_id=batch_id,
                published_at=stamp,
                changes=changes,
                sources=sources,
                sessions=days,
            )
            # An ID already embedded in a different parent is not a
            # receipt from this stream; never give it a new timestamp.
            require(update.raw != raw, _CONFLICT)
            horizon = digest(encoded([d.isoformat() for d in days]))
            path = directory / (update.sha256 + ".json")
            if previous:
                require(
                    previous["sha256"] == update.sha256
                    and previous["sessions"] == horizon,
                    _CONFLICT,
                )
            # Validate before planning or retaining anything: even a shared
            # source in this batch must not mask a missing ancestor file.
            replay = previous is not None and state["pending"] is None
            _verify_prefix(directory, update, state["batches"], include_current=replay)
            if replay:
                return _receipt(previous, path, True)
            plan = _plan(projector, cur, raw, update, stamp)
            if previous:
                require(plan == previous["plan"], _CONFLICT)
            else:
                entry = dict(
                    parent=expected_sha256,
                    sha256=update.sha256,
                    sessions=horizon,
                    published_at=stamp.isoformat(),
                    plan=plan,
                    results={},
                )
                state["batches"][batch_id] = entry
                state["pending"] = batch_id
                atomic(journal, state)

        entry = state["batches"][batch_id]
        for sha, label in _proofs(changes).items():
            _retain(directory / (sha + ".source"), sources[label])
        _retain(path, update.raw)
        sync_directory(directory)
        with bind_stock_status(update.raw, expected_sha256=update.sha256):
            for week, version in plan.items():
                if week in entry["results"]:
                    continue
                value = (
                    _recover(store, version, stamp, update.sha256) if previous else None
                )
                if value is None:
                    value = projector.refresh(
                        date.fromisoformat(week), source_cutoff=stamp
                    )
                require(
                    value
                    and value["version"] == version
                    and value["source_cutoff"] == stamp
                    and value["published_at"] > stamp,
                    _UNPROVEN,
                )
                entry["results"][week] = dict(
                    version=version,
                    scope=value["scope"],
                    published_at=value["published_at"].isoformat(),
                )
                atomic(journal, state)
        state.update(head=update.sha256, pending=None)
        atomic(journal, state)
        return _receipt(entry, path, previous is not None)
