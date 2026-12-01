"""End-to-end switch fixtures: paused responses, conflicts, pending and takeover."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from threading import Event, Lock
from urllib.parse import urlencode

from edition.workbench import sample_wav
from tests import StudioCase


ITEM = 'switch-fixture'
CHANGED = 'bytes=46-47'
SHARED = 'bytes=44-45'


def two_byte_wav(first, second):
    return sample_wav(2, (first, second))


def read_paused(room, path, span, entered, resume, *, drop=False):
    """Start a media request and return a future that yields its status/body once resumed."""
    def run():
        return room.request(path, range_value=span)
    return run


class SwitchFixtureCase(StudioCase):
    def seed_fixture(self):
        from edition.publish import publish_revision
        from takes.intake import admit_take
        a = admit_take(self.db, '甲稿', two_byte_wav(7, 8)).take
        b1 = admit_take(self.db, '乙初稿', two_byte_wav(1, 2)).take
        publish_revision(self.db, ITEM, 'A', a.id, '对听样例')
        publish_revision(self.db, ITEM, 'B', b1.id, '对听样例')
        b2 = admit_take(self.db, '乙复剪', two_byte_wav(1, 3)).take
        revision = publish_revision(self.db, ITEM, 'B', b2.id, '更正第二帧').revision
        # Return the layout to B1 so a switch sheet starts from the old take, while the
        # separate B2 revision stays readable as the candidate.
        from edition.layout import set_current_revision
        from edition.revisions import get_revision
        b1_revision = self.db.execute(
            "SELECT id FROM revisions WHERE item = ? AND lane = 'B' AND take_id = ?",
            (ITEM, b1.id)).fetchone()[0]
        set_current_revision(self.db, get_revision(self.db, b1_revision))
        self.a, self.b1, self.b2, self.b2_revision = a, b1, b2, revision

    def open_switch(self):
        client = getattr(self, 'client', None) or self.room()
        response = client.request('/review?' + urlencode({'item': ITEM, 'mode': 'switch'}))
        self.assertEqual(response.status, 303)
        return client.page(response.headers['Location'])

    def candidate_id(self):
        return self.b2_revision.id

    def submit(self, page, seen, candidate):
        client = self.client
        return client.request('/review/switch', method='POST', fields={
            'review': str(page.id), 'seen_b': str(seen), 'candidate_b': str(candidate)})


class SwitchDeliveryTests(SwitchFixtureCase):
    """A paused response is pending only while its unwritten tail differs from the candidate."""

    def _paused_pair(self, span):
        entered = Event()
        resume = Event()
        gate = {'dropped': False}

        def pause(delivery):
            if delivery.source.lane != 'B':
                return
            if 'delivery' not in gate:
                gate['delivery'] = delivery.id
                entered.set()
            if not resume.wait(10):
                raise TimeoutError('测试未释放已受理响应')
            if gate['dropped'] and delivery.id == gate['delivery']:
                raise ConnectionResetError('暂停的取段在正文前断开')

        self.client = self.room(before_body=pause)
        return self.client, entered, resume, gate

    def test_pending_then_abort_and_retry(self):
        self.seed_fixture()
        room, entered, resume, gate = self._paused_pair(CHANGED)
        page = self.open_switch()
        seen = page.lanes['B'].revision_id
        path = page.lanes['B'].player
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(room.request, path, range_value=CHANGED)
            try:
                self.assertTrue(entered.wait(5))
                first = self.submit(page, seen, self.candidate_id())
                self.assertEqual(first.status, 409)
                self.assertIn('稍后重试', first.body.decode('utf-8'))
                gate['dropped'] = True
            finally:
                resume.set()
            held = future.result(timeout=10)
        self.assertEqual((held.status, held.body), (206, b''))
        # The old response aborted before writing; the same claim now succeeds.
        second = self.submit(page, seen, self.candidate_id())
        self.assertEqual(second.status, 200)
        audio = room.request(path, range_value=CHANGED)
        self.assertEqual((audio.status, audio.body.hex()), (206, '0300'))

    def test_written_conflict_blocks(self):
        self.seed_fixture()
        room, entered, resume, gate = self._paused_pair(CHANGED)
        page = self.open_switch()
        seen = page.lanes['B'].revision_id
        path = page.lanes['B'].player
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(room.request, path, range_value=CHANGED)
            try:
                self.assertTrue(entered.wait(5))
                self.assertEqual(self.submit(page, seen, self.candidate_id()).status, 409)
            finally:
                resume.set()
            held = future.result(timeout=10)
        self.assertEqual(held.body.hex(), '0200')
        blocked = self.submit(page, seen, self.candidate_id())
        self.assertEqual(blocked.status, 409)
        self.assertIn('冲突', blocked.body.decode('utf-8'))
        audio = room.request(path, range_value=CHANGED)
        self.assertEqual(audio.body.hex(), '0200')

    def test_identical_in_flight_is_not_pending(self):
        self.seed_fixture()
        room, entered, resume, gate = self._paused_pair(SHARED)
        page = self.open_switch()
        seen = page.lanes['B'].revision_id
        path = page.lanes['B'].player
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(room.request, path, range_value=SHARED)
            try:
                self.assertTrue(entered.wait(5))
                switched = self.submit(page, seen, self.candidate_id())
                self.assertEqual(switched.status, 200)
            finally:
                resume.set()
            held = future.result(timeout=10)
        self.assertEqual((held.status, held.body.hex()), (206, '0100'))
        # After the switch the old address serves the candidate's identical bytes.
        self.assertEqual(room.request(path, range_value=SHARED).body.hex(), '0100')
        self.assertEqual(room.request(path, range_value=CHANGED).body.hex(), '0300')

    def test_no_swaying_after_switch(self):
        """Once switched, an old differing response may not write the differing tail."""
        self.seed_fixture()
        entered = Event()
        release = Event()

        def pause(delivery):
            if delivery.source.lane != 'B':
                return
            entered.set()
            release.wait(10)

        room = self.room(before_body=pause)
        self.client = room
        page = self.open_switch()
        seen = page.lanes['B'].revision_id
        path = page.lanes['B'].player
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(room.request, path, range_value=SHARED)
            self.assertTrue(entered.wait(5))
            self.assertEqual(self.submit(page, seen, self.candidate_id()).status, 200)
            release.set()
            held = future.result(timeout=10)
        self.assertEqual(held.body.hex(), '0100')
