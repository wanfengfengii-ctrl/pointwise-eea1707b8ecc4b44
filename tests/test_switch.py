from urllib.parse import urlencode

from edition.layout import get_current_layout
from edition.publish import publish_revision
from edition.workbench import sample_wav
from takes.intake import admit_take
from demo import running_room
from tests import StudioCase


ITEM = 'switch-test'


def two_byte_wav(first, second):
    """A 48-byte, 8 kHz, 16-bit mono WAV whose payload is exactly two frames."""
    return sample_wav(2, (first, second))


class SwitchCase(StudioCase):
    def seed_switch_item(self):
        """Publish A1 and B1 so a switch sheet can be opened while B1 is effective."""
        room = self.room()
        a = admit_take(self.db, '甲稿', two_byte_wav(7, 8)).take
        b1 = admit_take(self.db, '乙初稿', two_byte_wav(1, 2)).take
        publish_revision(self.db, ITEM, 'A', a.id, '对听样例')
        publish_revision(self.db, ITEM, 'B', b1.id, '对听样例')
        self.a, self.b1 = a, b1
        self.client = room
        return room

    def publish_b2(self, first=1, second=3, frames=2, source='乙复剪', restore=True):
        """Admit a candidate B revision, then move the layout back to B1 by default."""
        wav = sample_wav(frames, (first, second)) if frames != 2 else two_byte_wav(first, second)
        take = admit_take(self.db, source, wav).take
        revision = publish_revision(self.db, ITEM, 'B', take.id, '更正第二帧').revision
        if restore:
            from edition.layout import set_current_revision
            from edition.revisions import get_revision
            b1_revision = self.db.execute(
                "SELECT id FROM revisions WHERE item = ? AND lane = 'B' AND take_id = ?",
                (ITEM, self.b1.id),
            ).fetchone()[0]
            set_current_revision(self.db, get_revision(self.db, b1_revision))
        return take, revision.id

    def open_switch(self):
        response = self.client.request('/review?' + urlencode({'item': ITEM, 'mode': 'switch'}))
        self.assertEqual(response.status, 303)
        return self.client.page(response.headers['Location'])

    def sheet_b_take(self, page):
        row = self.db.execute(
            "SELECT r.take_id FROM review_selections s JOIN revisions r ON r.id = s.revision_id "
            "WHERE s.review_id = ? AND s.lane = 'B'", (page.id,)).fetchone()
        return row[0]

    def submit(self, page, seen, candidate):
        return self.client.request('/review/switch', method='POST', fields={
            'review': str(page.id), 'seen_b': str(seen), 'candidate_b': str(candidate)})


class SwitchTests(SwitchCase):
    def test_happy_path(self):
        self.seed_switch_item()
        page = self.open_switch()
        self.assertEqual(page.mode, 'switch')
        old_b = page.lanes['B']
        self.assertEqual(old_b.revision, 'B1')
        candidate, candidate_id = self.publish_b2()
        # Refresh the page so the new candidate shows up.
        page = self.client.page(page.location)
        self.assertIn(candidate_id, [rev for rev in self._candidate_ids(page)])
        response = self.submit(page, old_b.revision_id, candidate_id)
        self.assertEqual(response.status, 200)
        html = response.body.decode('utf-8')
        self.assertIn('原乙 B1', html)
        self.assertIn('有效乙 B2', html)
        self.assertEqual(response.headers.get('X-Switch-Outcome'), 'allowed')
        refreshed = self.client.page(page.location)
        self.assertEqual(refreshed.lanes['B'].take_id, candidate.id)
        self.assertEqual(refreshed.lanes['B'].player, old_b.player)
        self.assertEqual(self.sheet_b_take(page), candidate.id)
        # Media at the original address now serves the effective take.
        audio = self.client.request(old_b.player, range_value='bytes=46-47')
        self.assertEqual((audio.status, audio.body.hex()), (206, '0300'))
        # A second switch attempt is refused.
        again = self.submit(page, old_b.revision_id, candidate_id)
        self.assertEqual(again.status, 409)
        self.assertIn('已经办理过接替', again.body.decode('utf-8'))

    def _candidate_ids(self, page):
        html = self.client.request(page.location).body.decode('utf-8')
        return [int(value) for value in __import__('re').findall(r'name="candidate_b" value="(\d+)"', html)]

    def test_format_mismatch(self):
        self.seed_switch_item()
        page = self.open_switch()
        odd_take, odd_revision = self.publish_b2(1, 3, frames=3, source='乙异长')
        page = self.client.page(page.location)
        response = self.submit(page, page.lanes['B'].revision_id, odd_revision)
        self.assertEqual(response.status, 422)
        self.assertIn('总长', response.body.decode('utf-8'))
        self.assertEqual(self.sheet_b_take(page), self.b1.id)

    def test_seen_is_stale(self):
        self.seed_switch_item()
        page = self.open_switch()
        _, candidate_id = self.publish_b2()
        response = self.submit(page, candidate_id, candidate_id)
        self.assertEqual(response.status, 409)
        self.assertIn('过期', response.body.decode('utf-8'))
        self.assertEqual(self.sheet_b_take(page), self.b1.id)

    def test_same_revision_candidate(self):
        self.seed_switch_item()
        page = self.open_switch()
        seen = page.lanes['B'].revision_id
        response = self.submit(page, seen, seen)
        self.assertEqual(response.status, 409)
        self.assertEqual(get_current_layout(self.db, ITEM).b.take_id, self.b1.id)

    def test_normal_review_cannot_switch(self):
        self.seed_switch_item()
        page = self.client.open_review(ITEM)
        self.assertEqual(page.mode, 'normal')
        _, candidate_id = self.publish_b2()
        response = self.submit(page, page.lanes['B'].revision_id, candidate_id)
        self.assertEqual(response.status, 409)

    def test_unknown_and_bad_forms(self):
        self.seed_switch_item()
        page = self.open_switch()
        unknown = self.client.request('/review/switch', method='POST', fields={
            'review': '99999', 'seen_b': '1', 'candidate_b': '2'})
        self.assertEqual(unknown.status, 404)
        bad = self.client.request('/review/switch', method='POST', fields={'review': str(page.id)})
        self.assertEqual(bad.status, 400)
        not_numeric = self.client.request('/review/switch', method='POST', fields={
            'review': 'abc', 'seen_b': '1', 'candidate_b': '2'})
        self.assertEqual(not_numeric.status, 400)

    def test_switch_from_other_item(self):
        self.seed_switch_item()
        other = admit_take(self.db, '别的乙', two_byte_wav(1, 4)).take
        publish_revision(self.db, 'other-item', 'B', other.id, '他条乙')
        foreign_revision = self.db.execute(
            "SELECT id FROM revisions WHERE item = 'other-item' AND lane = 'B'").fetchone()[0]
        page = self.open_switch()
        response = self.submit(page, page.lanes['B'].revision_id, foreign_revision)
        self.assertEqual(response.status, 409)
        self.assertIn('同一条目', response.body.decode('utf-8'))

    def test_switch_preserves_a_and_normal_pages(self):
        self.seed_switch_item()
        normal = self.client.open_review(ITEM)
        page = self.open_switch()
        self.assertEqual(page.lanes['A'].take_id, self.a.id)
        candidate, candidate_id = self.publish_b2()
        page = self.client.page(page.location)
        self.assertEqual(self.submit(page, page.lanes['B'].revision_id, candidate_id).status, 200)
        # The normal sheet keeps serving its own effective B and A.
        still = self.client.page(normal.location)
        self.assertEqual(still.lanes['B'].take_id, self.b1.id)
        audio = self.client.request(normal.lanes['B'].player, range_value='bytes=46-47')
        self.assertEqual(audio.body.hex(), '0200')

    def test_closed_sheet_cannot_switch(self):
        self.seed_switch_item()
        page = self.open_switch()
        _, candidate_id = self.publish_b2()
        closed = self.client.finish(page)
        self.assertEqual(closed.state, 'closed')
        response = self.submit(page, page.lanes['B'].revision_id, candidate_id)
        self.assertEqual(response.status, 409)
        # New segment requests after closing still return 410.
        refused = self.client.request(page.lanes['B'].player, range_value='bytes=46-47')
        self.assertEqual(refused.status, 410)

    def test_restart_recalls_switch_result(self):
        self.seed_switch_item()
        page = self.open_switch()
        seen = page.lanes['B'].revision_id
        candidate, candidate_id = self.publish_b2()
        page = self.client.page(page.location)
        self.assertEqual(self.submit(page, seen, candidate_id).status, 200)
        closed = self.client.finish(page)
        self.assertEqual(closed.state, 'closed')
        # Reopen the same workspace: the result survives and the closed URL still refuses.
        with running_room(self.workspace) as restarted:
            recalled = restarted.page(page.location)
            self.assertEqual((recalled.state, recalled.lanes['B'].take_id), ('closed', candidate.id))
            html = restarted.request(page.location).body.decode('utf-8')
            self.assertIn('原乙 B1', html)
            self.assertIn('有效乙 B2', html)
            refusal = restarted.request(page.lanes['B'].player, range_value='bytes=46-47')
            self.assertEqual(refusal.status, 410)

    def test_open_player_serves_effective_after_restart(self):
        self.seed_switch_item()
        page = self.open_switch()
        seen = page.lanes['B'].revision_id
        candidate, candidate_id = self.publish_b2()
        page = self.client.page(page.location)
        self.assertEqual(self.submit(page, seen, candidate_id).status, 200)
        with running_room(self.workspace) as restarted:
            audio = restarted.request(page.lanes['B'].player, range_value='bytes=46-47')
            self.assertEqual((audio.status, audio.body.hex()), (206, '0300'))
            self.assertEqual(restarted.page(page.location).lanes['B'].take_id, candidate.id)
            # Repeated unclosed sheet stays usable.
            self.assertEqual(restarted.request(page.location).status, 200)

    def test_unreadable_candidate_refused(self):
        self.seed_switch_item()
        page = self.open_switch()
        seen = page.lanes['B'].revision_id
        candidate, candidate_id = self.publish_b2(restore=True)
        from takes.retire import retire_take
        self.assertEqual(retire_take(self.db, candidate.id).state, 'reclaimed')
        r = self.submit(page, seen, candidate_id)
        self.assertEqual(r.status, 409)
        self.assertIn('不可读', r.body.decode('utf-8'))
        self.assertEqual(self.sheet_b_take(page), self.b1.id)

    def test_other_item_unaffected(self):
        self.seed_switch_item()
        other_a = admit_take(self.db, '他条甲', two_byte_wav(5, 6)).take
        other_b = admit_take(self.db, '他条乙', two_byte_wav(5, 7)).take
        publish_revision(self.db, 'other-item', 'A', other_a.id, '他条')
        publish_revision(self.db, 'other-item', 'B', other_b.id, '他条')
        other = self.client.open_review('other-item')
        page = self.open_switch()
        seen = page.lanes['B'].revision_id
        candidate, candidate_id = self.publish_b2()
        page = self.client.page(page.location)
        self.assertEqual(self.submit(page, seen, candidate_id).status, 200)
        self.assertEqual(self.client.request(other.lanes['B'].player, range_value='bytes=46-47').body,
                         bytes.fromhex('0700'))
        self.assertEqual(self.client.request(other.location).status, 200)

    def test_pcm_layout_fields(self):
        wav = two_byte_wav(1, 2)
        take = admit_take(self.db, '尺寸样例', wav).take
        from takes.catalog import get_take
        stored = get_take(self.db, take.id)
        self.assertEqual((stored.data_offset, stored.data_size), (44, 4))
        self.assertEqual(stored.file_size, 48)
