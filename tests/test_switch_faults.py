"""The SWITCH.md fault scenario: abort before body allows a switch; a partial write conflicts."""
from urllib.parse import urlencode

from edition.publish import publish_revision
from edition.workbench import sample_wav
from switch_fixture import read_range, running_fixture
from takes.intake import admit_take
from tests import StudioCase


ITEM = 'switch-faults'
CHANGED = 'bytes=46-47'
BEFORE = 'before'
PARTIAL = 'partial'


def two_byte_wav(first, second):
    return sample_wav(2, (first, second))


class SwitchFaultTests(StudioCase):
    def seed_fixture(self):
        a = admit_take(self.db, '甲稿', two_byte_wav(7, 8)).take
        b1 = admit_take(self.db, '乙初稿', two_byte_wav(1, 2)).take
        publish_revision(self.db, ITEM, 'A', a.id, '对听样例')
        publish_revision(self.db, ITEM, 'B', b1.id, '对听样例')
        self.a, self.b1 = a, b1

    def publish_candidate(self):
        candidate = admit_take(self.db, '乙复剪', two_byte_wav(1, 3)).take
        revision = publish_revision(self.db, ITEM, 'B', candidate.id, '更正第二帧').revision
        return candidate, revision

    def open_switch(self, room):
        response = room.request('/review?' + urlencode({'item': ITEM, 'mode': 'switch'}))
        self.assertEqual(response.status, 303)
        return room.page(response.headers['Location'])

    def submit(self, room, page, seen, candidate):
        return room.request('/review/switch', method='POST', fields={
            'review': str(page.id), 'seen_b': str(seen), 'candidate_b': str(candidate)})

    def test_abort_before_body_allows_switch(self):
        self.seed_fixture()
        holds = {}
        with running_fixture(self.workspace, holds) as room:
            page = self.open_switch(room)
            old_path = page.lanes['B'].player
            candidate, candidate_revision = self.publish_candidate()
            # A prior read aborted after headers, before any body byte.
            aborted = read_range(room, old_path, CHANGED, BEFORE)
            self.assertEqual(aborted, (206, 'bytes 46-47/48', ''))
            seen = page.lanes['B'].revision_id
            response = self.submit(room, page, seen, candidate_revision.id)
            self.assertEqual(response.status, 200)
            # At the old address the effective take now answers.
            self.assertEqual(read_range(room, old_path, CHANGED),
                             (206, 'bytes 46-47/48', '0300'))

    def test_partial_write_blocks_switch(self):
        self.seed_fixture()
        holds = {}
        with running_fixture(self.workspace, holds) as room:
            page = self.open_switch(room)
            old_path = page.lanes['B'].player
            candidate, candidate_revision = self.publish_candidate()
            partial = read_range(room, old_path, CHANGED, PARTIAL)
            self.assertEqual(partial, (206, 'bytes 46-47/48', '02'))
            seen = page.lanes['B'].revision_id
            response = self.submit(room, page, seen, candidate_revision.id)
            self.assertEqual(response.status, 409)
            self.assertIn('冲突', response.body.decode('utf-8'))
            # The original address still serves the old effective take.
            self.assertEqual(read_range(room, old_path, CHANGED),
                             (206, 'bytes 46-47/48', '0200'))
