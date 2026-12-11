"""Relate by Neo4j: an embedded, folder-based graph of what each run reviewed.

Model: (:Run {id})-[:REVIEWED {state, position}]->(:Dataset {id, title, publisher})
                                                     -[:HAS_FINDING]->(:Finding {run_id, dataset_id, text})

Retries are safe because every write is a MERGE on a stable key, never a CREATE. An
interrupted summarize_dataset step re-runs from its start, and its second write lands on the
same nodes and relationship instead of adding new ones. Tested with relate-db 1.6.0: writes
persist even without commit() when the process is killed, so idempotency comes from MERGE,
not from rollback.

The Finding is keyed on {run_id, dataset_id}, not on its text: a retried step calls the LLM
again and gets different text, so keying on text would create a duplicate. Per-run state
lives on the REVIEWED relationship because Dataset nodes are shared across runs.
"""
from __future__ import annotations

import atexit
import os
import threading
from concurrent.futures import ThreadPoolExecutor

import relate

DB_PATH = os.environ.get("BRIEFING_DB", "briefing.relate")

# Relate connections are thread-affine (DB-API threadsafety = 1): a connection may only be
# used on the thread that opened it. Workflow activities run on a pool of worker threads and
# the API on another, so every graph call is funneled through this ONE dedicated thread,
# which opens the connection and runs all queries. It also serializes access to the store.
_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="relate")
_db = None


def _conn():
    global _db  # only ever touched on the dedicated thread
    if _db is None:
        _db = relate.connect(DB_PATH)
    return _db


def _on_db_thread(fn, *args):
    return _executor.submit(fn, *args).result()


def _close() -> None:
    global _db
    if _db is not None:
        _db.close()
        _db = None


def _shutdown() -> None:
    # Close on the owning thread before interpreter teardown; otherwise the connection's
    # __del__ runs on the wrong thread at exit and the native layer panics (harmless, noisy).
    try:
        _executor.submit(_close).result(timeout=5)
    except Exception:
        pass
    _executor.shutdown(wait=False)


# threading's exit hooks run (newest first) BEFORE concurrent.futures joins its workers, so
# the DB thread is still alive to close its own connection. atexit runs too late for that.
try:
    threading._register_atexit(_shutdown)
except Exception:  # private API; fall back to atexit if it ever changes
    atexit.register(_shutdown)


RECORD = """
MERGE (r:Run {id: $run})
MERGE (d:Dataset {id: $id})
SET d.title = $title, d.publisher = $publisher
MERGE (r)-[rv:REVIEWED]->(d)
SET rv.state = 'summarized', rv.position = $position
MERGE (f:Finding {run_id: $run, dataset_id: $id})
SET f.text = $text
MERGE (d)-[:HAS_FINDING]->(f)
"""


def record_dataset(run_id: str, dataset_id: str, title: str, publisher: str,
                   position: int, text: str) -> None:
    def _write():
        db = _conn()
        db.execute(RECORD, {"run": run_id, "id": dataset_id, "title": title,
                            "publisher": publisher, "position": position, "text": text})
        db.commit()
    _on_db_thread(_write)


REVIEWED = """
MATCH (r:Run {id: $run})-[rv:REVIEWED]->(d:Dataset)
OPTIONAL MATCH (d)-[:HAS_FINDING]->(f:Finding {run_id: $run})
RETURN rv.position AS position, d.id AS id, d.title AS title, d.publisher AS publisher,
       rv.state AS state, f.text AS finding
ORDER BY position
"""


def reviewed(run_id: str) -> list[dict]:
    return _on_db_thread(lambda: _conn().execute(REVIEWED, {"run": run_id}).fetchall())


def counts() -> list[dict]:
    return _on_db_thread(
        lambda: _conn().execute("MATCH (n) RETURN labels(n) AS labels, count(*) AS n").fetchall())
