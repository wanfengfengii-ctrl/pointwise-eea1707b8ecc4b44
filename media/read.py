import sqlite3
from collections.abc import Callable, Generator, Iterable
from contextlib import closing
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler

from edition.workspace import read_transaction, write_transaction
from media.delivery import (Delivery, block_started, block_written, record_acceptance,
                            record_completion)
from media.ranges import resolve_byte_range
from media.resolve import resolve_media_source
from media.response import MediaResponse, prepare_response, write_response
from takes.assets import read_asset, read_asset_chunks


@dataclass(frozen=True)
class ReadOutcome:
    delivery: Delivery
    response: MediaResponse


def accept_read(db: sqlite3.Connection, review_id: int, lane: str, range_header: str | None) -> ReadOutcome:
    with write_transaction(db):
        source = resolve_media_source(db, review_id, lane)
        span = resolve_byte_range(range_header, source.file_size)
        delivery = record_acceptance(db, source, span)
        outcome = ReadOutcome(delivery, prepare_response(span))
    return outcome


def _effective_take(db: sqlite3.Connection, delivery: Delivery) -> int | None:
    """If this sheet has switched away from the response's take, the take now in force."""
    row = db.execute(
        'SELECT candidate_take_id FROM take_switches WHERE review_id = ? AND original_take_id = ?',
        (delivery.source.review_id, delivery.source.take_id),
    ).fetchone()
    return None if row is None else row['candidate_take_id']


def _guard_chunks(db: sqlite3.Connection, delivery: Delivery,
                  chunks: Iterable[bytes]) -> Generator[bytes, None, None]:
    """Stop an old response before it writes bytes that differ from the take now in force."""
    offset = delivery.span.first
    for chunk in chunks:
        with read_transaction(db):
            effective = _effective_take(db, delivery)
        if effective is not None:
            replacement = b''.join(read_asset(db, effective, offset, len(chunk)))
            if replacement != chunk:
                raise ConnectionAbortedError('接替生效后旧响应不得写出异文')
        yield chunk
        offset += len(chunk)


def serve_read(db: sqlite3.Connection, handler: BaseHTTPRequestHandler, review_id: int, lane: str,
               range_header: str | None, *, before_body: Callable[[Delivery], None] | None = None) -> ReadOutcome:
    outcome = accept_read(db, review_id, lane, range_header)
    delivery = outcome.delivery
    span = delivery.span
    written = False

    def before_body_hook() -> None:
        if before_body is not None:
            before_body(delivery)

    def on_chunk_start(written_bytes: int, length: int) -> None:
        with write_transaction(db):
            block_started(db, delivery.id, written_bytes, length)

    def on_chunk_written(written_bytes: int) -> None:
        with write_transaction(db):
            block_written(db, delivery.id, written_bytes)

    try:
        with closing(read_asset_chunks(db, delivery.source.take_id, span.first, span.length)) as raw:
            write_response(handler, outcome.response, _guard_chunks(db, delivery, raw),
                           before_body=before_body_hook,
                           on_chunk_start=on_chunk_start,
                           on_chunk_written=on_chunk_written)
        written = True
    finally:
        with write_transaction(db):
            record_completion(db, delivery.id, written=written)
    return outcome
