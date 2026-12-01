import sqlite3
from dataclasses import dataclass

from edition.revisions import Revision, get_revision
from edition.workspace import write_transaction
from media.conflict import ConflictReason, DeliveryConflict
from media.delivery import Delivery, all_deliveries
from takes.assets import asset_available, read_asset
from takes.catalog import TakeRecord, get_take


class SwitchUnavailable(LookupError):
    """The sheet or the submitted revisions no longer qualify for a switch."""

    def __init__(self, message: str, *, status: int = 409):
        super().__init__(message)
        self.status = status


class FormatMismatch(ValueError):
    """The candidate WAV does not share the effective B layout."""

    def __init__(self, message: str, *, status: int = 422):
        super().__init__(message)
        self.status = status


@dataclass(frozen=True)
class SwitchRecord:
    review_id: int
    item: str
    original: Revision
    candidate: Revision
    verdict: str


def _read_span(db: sqlite3.Connection, take_id: int, first: int, last: int) -> bytes:
    if first > last:
        return b''
    return b''.join(read_asset(db, take_id, first, last - first + 1))


def _spans_equal(db: sqlite3.Connection, old_take_id: int, new_take_id: int, first: int, last: int) -> bool:
    if first > last:
        return True
    return _read_span(db, old_take_id, first, last) == _read_span(db, new_take_id, first, last)


def _layout_matches(original: TakeRecord, candidate: TakeRecord) -> bool:
    return (
        original.pcm == candidate.pcm
        and original.frames == candidate.frames
        and original.file_size == candidate.file_size
        and original.data_offset is not None
        and original.data_size == candidate.data_size
        and original.data_offset == candidate.data_offset
    )


def _revision_for(db: sqlite3.Connection, item: str, lane: str, revision_id: int) -> Revision:
    revision = get_revision(db, revision_id)
    if revision is None:
        raise SwitchUnavailable('所选修订不存在')
    if revision.item != item or revision.lane != lane:
        raise SwitchUnavailable('所选修订不在这张单的同一条目同一栏位')
    return revision


def _readable_take(db: sqlite3.Connection, revision: Revision, message: str) -> TakeRecord:
    take = get_take(db, revision.take_id)
    if take is None or not asset_available(db, take.id):
        raise SwitchUnavailable(message)
    return take


def get_switch(db: sqlite3.Connection, review_id: int) -> SwitchRecord | None:
    row = db.execute('SELECT * FROM take_switches WHERE review_id = ?', (review_id,)).fetchone()
    if row is None:
        return None
    original = get_revision(db, row['original_revision_id'])
    candidate = get_revision(db, row['candidate_revision_id'])
    if original is None or candidate is None:
        raise RuntimeError('接替记录缺少修订')
    return SwitchRecord(review_id, row['item'], original, candidate,
                        f'原乙 {original.mark} 接替为 {candidate.mark}')


def _check_deliveries(db: sqlite3.Connection, review_id: int,
                      original: TakeRecord, candidate: TakeRecord) -> None:
    """Block a switch when a known or still-possible old write diverges from the candidate."""
    conflict = False
    pending = False
    for delivery in all_deliveries(db, review_id, 'B'):
        if delivery.source.take_id != original.id or delivery.span.total != original.file_size:
            continue
        # Bytes already handed to the network (or whose block was started) must match.
        emitted_end = delivery.emitted_end()
        if emitted_end >= delivery.span.first:
            if not _spans_equal(db, original.id, candidate.id, delivery.span.first, emitted_end):
                conflict = True
        # Bytes an accepted response could still write only make the switch pending.
        if _still_accepted(db, delivery.id):
            flight_start = delivery.in_flight_start()
            if flight_start <= delivery.span.last:
                if not _spans_equal(db, original.id, candidate.id, flight_start, delivery.span.last):
                    pending = True
    if conflict:
        raise DeliveryConflict(ConflictReason.CONFLICT)
    if pending:
        raise DeliveryConflict(ConflictReason.PENDING)


def _still_accepted(db: sqlite3.Connection, delivery_id: int) -> bool:
    row = db.execute('SELECT state FROM deliveries WHERE id = ?', (delivery_id,)).fetchone()
    return row is not None and row['state'] == 'accepted'


def switch_b_lane(db: sqlite3.Connection, review_id: int, seen_b: int, candidate_b: int) -> SwitchRecord:
    with write_transaction(db):
        review = db.execute('SELECT item, closed, mode FROM reviews WHERE id = ?', (review_id,)).fetchone()
        if review is None:
            raise SwitchUnavailable('未找到该对听单', status=404)
        if review['mode'] != 'switch':
            raise SwitchUnavailable('这张不是可接替单')
        if review['closed']:
            raise SwitchUnavailable('对听单已结束，不能接替')
        if get_switch(db, review_id) is not None:
            raise SwitchUnavailable('这张单已经办理过接替')

        selection = db.execute(
            "SELECT revision_id FROM review_selections WHERE review_id = ? AND lane = 'B'",
            (review_id,),
        ).fetchone()
        if selection is None:
            raise SwitchUnavailable('这张单没有乙栏可选修订')
        original = _revision_for(db, review['item'], 'B', selection['revision_id'])
        if seen_b != original.id:
            raise SwitchUnavailable('页上所见乙修订已过期，请刷新后重试')
        candidate = _revision_for(db, review['item'], 'B', candidate_b)
        if candidate.id == original.id:
            raise SwitchUnavailable('请选择另一份乙修订作为候选')

        original_take = _readable_take(db, original, '有效乙的录音已不可读')
        candidate_take = _readable_take(db, candidate, '所选候选乙的录音已不可读')
        if not _layout_matches(original_take, candidate_take):
            raise FormatMismatch('候选乙的声道、采样率、位宽、帧数、数据起点或总长与有效乙不同')

        _check_deliveries(db, review_id, original_take, candidate_take)

        db.execute(
            'UPDATE review_selections SET revision_id = ? WHERE review_id = ? AND lane = ?',
            (candidate.id, review_id, 'B'),
        )
        db.execute(
            '''INSERT INTO take_switches(review_id, item, original_revision_id, original_take_id,
                                        seen_revision_id, candidate_revision_id, candidate_take_id)
               VALUES (?, ?, ?, ?, ?, ?, ?)''',
            (review_id, review['item'], original.id, original.take_id,
             seen_b, candidate.id, candidate.take_id),
        )
        record = SwitchRecord(review_id, review['item'], original, candidate,
                              f'原乙 {original.mark} 接替为 {candidate.mark}')
    return record
