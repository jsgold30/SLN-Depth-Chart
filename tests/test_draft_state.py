import copy
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import app


class DraftStateTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.config = patch.multiple(app, USE_POSTGRES=False,
                                     DB_PATH=os.path.join(self.temp.name, 'draft.db'))
        self.config.start()
        self.addCleanup(self.config.stop)
        self.client = app.app.test_client()

    def store(self, state):
        db = app.get_db()
        try:
            db.execute('INSERT INTO draft_state (id, data) VALUES (1, ?)', (json.dumps(state),))
            db.commit()
        finally:
            db.close()

    def load(self):
        response = self.client.get('/load_draft')
        self.assertEqual(response.status_code, 200)
        return response.get_json()

    def test_new_class_has_complete_ranks_and_no_old_reports(self):
        state = self.load()
        self.assertEqual(len(state['pool']), 75)
        self.assertEqual(state['pool'][0]['name'], 'Lorenzo Isom')
        self.assertEqual(state['playerNotes'], {})
        for rank in ('sri', 'sro', 'srh', 'srd', 'srr', 'srp'):
            self.assertEqual(sorted(p[rank] for p in state['pool']), list(range(1, 76)))

    def test_reset_backs_up_results_and_preserves_order_and_notes(self):
        original = {'order': [{'name': 'A', 'draftedPlayer': 'Old', 'draftedPos': 'SF'}],
                    'results': [{'playerName': 'Old'}], 'currentPick': 1, 'skippedPick': 0,
                    'playerNotes': {'2043-355': 'Previous note'}}
        self.store(original)
        state = self.load()
        self.assertEqual(state['order'], [{'name': 'A', 'draftedPlayer': None, 'draftedPos': None}])
        self.assertEqual(state['results'], [])
        self.assertEqual(state['currentPick'], 0)
        self.assertIsNone(state['skippedPick'])
        self.assertEqual(state['playerNotes'], original['playerNotes'])
        self.assertEqual(self.load(), state)
        db = app.get_db()
        self.addCleanup(db.close)
        backup = db.execute('SELECT value FROM settings WHERE key=?', (app.DRAFT_RESET_KEY,)).fetchone()
        self.assertEqual(json.loads(backup[0]), original)

    def test_later_picks_and_edited_notes_survive_reload(self):
        state = self.load()
        state.update(order=[{'name': 'New team', 'draftedPlayer': state['pool'][0]['name']}], results=[{'playerName': state['pool'][0]['name']}],
                     currentPick=1, playerNotes={state['pool'][0]['id']: 'Edited note'})
        response = self.client.post('/save_draft', json=state)
        self.assertEqual(response.status_code, 200)
        state['pool'] = state['pool'][1:]
        self.assertEqual(self.load(), state)

    def test_stale_browser_cannot_restore_old_draft_or_clear_new_notes(self):
        state = self.load()
        stale = copy.deepcopy(state)
        stale.pop('state_revision')
        stale['order'] = [{'name': 'Old cached order'}]
        self.assertEqual(self.client.post('/save_draft', json=stale).status_code, 409)
        self.assertEqual(self.client.post('/clear_draft_notes').status_code, 409)
        self.assertEqual(self.load(), state)

    def test_explicit_note_clear_is_not_reseeded(self):
        self.load()
        response = self.client.post('/clear_draft_notes', json={'state_revision': app.DRAFT_STATE_REVISION, 'pool_client_version': app.DRAFT_POOL_CLIENT_VERSION})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.load()['playerNotes'], {})
        self.assertEqual(self.load()['playerNotes'], {})

    def test_failed_reset_rolls_back_marker_and_retains_original(self):
        original = {'playerNotes': [], 'order': [None]}
        self.store(original)
        with self.assertRaises(AttributeError):
            app.get_draft_db()
        db = app.get_db()
        try:
            self.assertIsNone(db.execute('SELECT value FROM settings WHERE key=?',
                                        (app.DRAFT_RESET_KEY,)).fetchone())
            state = db.execute('SELECT data FROM draft_state WHERE id=1').fetchone()
            self.assertEqual(json.loads(state[0]), original)
        finally:
            db.close()

    def test_page_renders_current_version_and_revision(self):
        response = self.client.get('/')
        self.assertEqual(response.status_code, 200)
        version = Path(app.__file__).with_name('VERSION').read_text().strip()
        self.assertIn(('v' + version).encode(), response.data)
        self.assertIn(('const DC_STATE_REVISION = "' + app.DRAFT_STATE_REVISION + '"').encode(), response.data)


if __name__ == '__main__':
    unittest.main()
