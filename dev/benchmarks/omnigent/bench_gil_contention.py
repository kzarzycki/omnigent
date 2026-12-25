"""What reading one spawn tree costs while another thread keeps the GIL busy.

A server under load always has such a thread. ``sqlite3`` releases the GIL for
every row and ``zstandard`` for every value, and winning it back takes up to one
switch interval, so the plain reads grow with the row count. Run it with::

    uv run --no-sync python dev/benchmarks/omnigent/bench_gil_contention.py --members 400
"""

from __future__ import annotations

import argparse
import json
import statistics
import tempfile
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path

from sqlalchemy import LargeBinary, select, type_coerce

from omnigent.db.bulk_read import fetch_rows
from omnigent.db.compression import _decompress_remembered, decode
from omnigent.db.db_models import SqlConversationMetadata
from omnigent.db.utils import get_or_create_engine, make_managed_session_maker
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore


@contextmanager
def _busy_thread() -> Iterator[None]:
    stop = threading.Event()

    def _spin() -> None:
        while not stop.is_set():
            sum(range(200))

    thread = threading.Thread(target=_spin, daemon=True)
    thread.start()
    try:
        yield
    finally:
        stop.set()
        thread.join()


def _median_ms(operation: Callable[[], object], repeats: int) -> float:
    samples = []
    for _ in range(repeats):
        started = time.perf_counter()
        operation()
        samples.append((time.perf_counter() - started) * 1000)
    return statistics.median(samples)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--members", type=int, default=400)
    parser.add_argument("--repeats", type=int, default=5)
    args = parser.parse_args()

    with tempfile.TemporaryDirectory() as tmpdir:
        uri = f"sqlite:///{Path(tmpdir) / 'bench.db'}"
        store = SqlAlchemyConversationStore(uri)
        root = store.create_conversation()
        for index in range(args.members):
            child = store.create_conversation(kind="sub_agent", parent_conversation_id=root.id)
            usage = {"total_cost_usd": index / 7, "by_model": {"model-a": {"input_tokens": index}}}
            store.set_session_usage(child.id, usage)

        usage_column = SqlConversationMetadata.session_usage
        statement = select(SqlConversationMetadata.id, type_coerce(usage_column, LargeBinary))
        sessions = make_managed_session_maker(get_or_create_engine(uri))

        def plain_rows() -> list[object]:
            with sessions() as session:
                return list(session.execute(statement).all())

        def bulk_rows() -> list[object]:
            with sessions() as session:
                return list(fetch_rows(session, statement))

        with sessions() as session:
            stored = [value for _, value in fetch_rows(session, statement) if value]

        def decode_each() -> None:
            for value in stored:
                _decompress_remembered.cache_clear()
                decode(value)

        def decode_remembered() -> None:
            for value in stored:
                decode(value)

        operations: dict[str, Callable[[], object]] = {
            "rows: one step each": plain_rows,
            "rows: fetch_rows": bulk_rows,
            "decode: every value": decode_each,
            "decode: remembered": decode_remembered,
        }
        idle = {name: _median_ms(run, args.repeats) for name, run in operations.items()}
        with _busy_thread():
            busy = {name: _median_ms(run, args.repeats) for name, run in operations.items()}
    report = {
        name: {"idle_ms": round(idle[name], 2), "busy_ms": round(busy[name], 2)} for name in idle
    }
    print(json.dumps({"members": args.members, "operations": report}, indent=2))


if __name__ == "__main__":
    main()
