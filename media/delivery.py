import sqlite3
from dataclasses import dataclass

from media.ranges import ByteSpan
from media.resolve import MediaSource


@dataclass(frozen=True)
class Delivery:
    id: int
    source: MediaSource
    span: ByteSpan
    written_bytes: int = 0
    boundary_bytes: int = 0

    @property
    def known_end(self) -> int:
        return self.span.first + self.written_bytes - 1 if self.written_bytes else self.span.first - 1

    def emitted_end(self) -> int:
        """Last absolute byte whose delivery is certain to have been attempted."""
        end = self.known_end
        if self.boundary_bytes:
            block_last = self.span.first + self.written_bytes + self.boundary_bytes - 1
            end = max(end, min(block_last, self.span.last))
        return end

    def in_flight_start(self) -> int:
        """First absolute byte an accepted response may still write."""
        return self.span.first + self.written_bytes


def record_acceptance(db: sqlite3.Connection, source: MediaSource, span: ByteSpan) -> Delivery:
    if source.file_size != span.total:
        raise ValueError('媒体来源与所承诺区间的总长不一致')
    result = db.execute(
        '''INSERT INTO deliveries(review_id, lane, take_id, first_byte, last_byte, file_size, state,
                                 written_bytes, boundary_bytes)
           VALUES (?, ?, ?, ?, ?, ?, 'accepted', 0, 0)''',
        (source.review_id, source.lane, source.take_id, span.first, span.last, span.total),
    )
    return Delivery(result.lastrowid, source, span)


def block_started(db: sqlite3.Connection, delivery_id: int, written_bytes: int, length: int) -> None:
    """Note that a body block of this length is about to be attempted."""
    db.execute(
        '''UPDATE deliveries SET written_bytes = ?, boundary_bytes = ?
           WHERE id = ? AND state = 'accepted' ''',
        (written_bytes, length, delivery_id),
    )


def block_written(db: sqlite3.Connection, delivery_id: int, written_bytes: int) -> None:
    db.execute(
        '''UPDATE deliveries SET written_bytes = ?, boundary_bytes = 0
           WHERE id = ? AND state = 'accepted' ''',
        (written_bytes, delivery_id),
    )


def record_completion(db: sqlite3.Connection, delivery_id: int, *, written: bool) -> None:
    """Finish a delivery. An incomplete write keeps its uncertain block for later reconciliation."""
    if written:
        db.execute(
            '''UPDATE deliveries SET state = 'complete', boundary_bytes = 0
               WHERE id = ? AND state = 'accepted' ''',
            (delivery_id,),
        )
    else:
        db.execute(
            "UPDATE deliveries SET state = 'aborted' WHERE id = ? AND state = 'accepted'",
            (delivery_id,),
        )


def all_deliveries(db: sqlite3.Connection, review_id: int, lane: str) -> list[Delivery]:
    rows = db.execute(
        '''SELECT id, review_id, lane, take_id, first_byte, last_byte, file_size,
                  written_bytes, boundary_bytes
           FROM deliveries WHERE review_id = ? AND lane = ? ORDER BY id''',
        (review_id, lane),
    ).fetchall()
    return [Delivery(
        row['id'],
        MediaSource(row['review_id'], row['lane'], row['take_id'], row['file_size']),
        ByteSpan(row['first_byte'], row['last_byte'], row['file_size'], True),
        row['written_bytes'],
        row['boundary_bytes'],
    ) for row in rows]


def has_incomplete_delivery(db: sqlite3.Connection, take_id: int) -> bool:
    return db.execute(
        "SELECT 1 FROM deliveries WHERE take_id = ? AND state = 'accepted' LIMIT 1",
        (take_id,),
    ).fetchone() is not None
