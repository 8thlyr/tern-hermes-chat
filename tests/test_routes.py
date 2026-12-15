"""Real SQLite lookups: a newer DM must not steal a pane or a pending send."""
from contextlib import closing
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import chat_routes as routes
from hermes_bridge import HermesBridge
from test_bridge import _FakeClient


class Routes(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        home = Path(self.enterContext(TemporaryDirectory())) / 'a #private? home'
        home.mkdir()
        self.enterContext(patch.object(routes, 'HERMES_HOME', home))
        (home / 'gateway_state.json').write_text(json.dumps({'served_profiles': ['default', 'work']}))
        self.db = self.enterContext(closing(sqlite3.connect(home / 'state.db')))
        self.db.execute('CREATE TABLE gateway_routing (session_key TEXT PRIMARY KEY, entry_json TEXT, updated_at INT)')
        self.dm = 'agent:main:telegram:dm:one'
        self.store(self.dm, 'first', 1)

    def store(self, key, sid, updated):
        with self.db:
            self.db.execute('INSERT OR REPLACE INTO gateway_routing VALUES (?, ?, ?)',
                            (key, json.dumps({'session_id': sid}), updated))

    def test_newest_valid_dm_per_served_profile(self):
        self.store('agent:main:telegram:dm:two', 'second', 2)
        self.store('agent:main:telegram:group:example', 'group', 3)
        self.store('agent:work:telegram:dm:three', 'third', 4)
        self.store('agent:retired:telegram:dm:four', 'other', 5)
        with self.db:
            self.db.execute("INSERT INTO gateway_routing VALUES ('agent:main:telegram:dm:bad', 'bad', 6)")
        self.assertEqual({p: row['session_id'] for p, row in routes.discover().items()},
                         {'default': 'second', 'work': 'third'})

    def test_profile_named_main_is_distinct_from_default(self):
        (routes.HERMES_HOME / 'gateway_state.json').write_text('{"served_profiles":["main","default"]}')
        self.store('agent:main~:telegram:dm:one', 'named', 9)
        found = routes.discover()
        self.assertEqual(found['default']['session_id'], 'first')
        self.assertEqual(found['main']['session_id'], 'named')

    def test_standalone_named_profile_ignores_default_dm(self):
        home = routes.HERMES_HOME / 'profiles' / 'work'
        home.mkdir(parents=True)
        self.store('agent:work:telegram:dm:sample', 'work-chat', 1)
        with closing(sqlite3.connect(home / 'state.db')) as db:
            self.db.backup(db)
        (home / 'gateway_state.json').write_text('{"served_profiles":[]}')
        with patch.object(routes, 'HERMES_HOME', home):
            self.assertEqual(list(routes.discover()), ['work'])

    async def test_rotation_rejects_stale_send_then_resumes_the_original_dm(self):
        bridge = HermesBridge()
        client = bridge.client = _FakeClient({'session.resume': lambda p: {
            'session_id': p['session_id'], 'subscription_id': 'reader', 'running': False}})
        events = []
        self.enterContext(patch('hermes_bridge.emit', side_effect=events.append))
        self.enterContext(patch.object(bridge, '_schedule_catalogs'))
        await bridge.attach()
        original = bridge.binding
        self.store(self.dm, 'rotated', 2)
        self.store('agent:main:telegram:dm:two', 'unrelated', 3)
        await bridge.handle_command({'op': 'send', 'binding': original, 'request_id': '1',
                                     'text': 'do not forward', 'queue': True})
        self.assertEqual(events[-1]['type'], 'submit_error')
        self.assertFalse(any(method == 'prompt.submit' for method, _ in client.calls))
        await bridge.attach(preserve_window=True)
        self.assertEqual(events[-1]['session_id'], 'rotated')
        self.assertNotEqual(bridge.binding, original)
        with self.db:
            self.db.execute('DELETE FROM gateway_routing WHERE session_key = ?', (self.dm,))
        self.assertFalse(await bridge.attach())
        self.assertEqual([params['session_id'] for method, params in client.calls if method == 'session.resume'],
                         ['first', 'rotated'])
