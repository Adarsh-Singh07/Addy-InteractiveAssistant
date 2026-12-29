import os, tempfile, sqlite3, unittest
from unittest.mock import patch, Mock
from app import db, atlas


class Bridge(unittest.TestCase):
    def test_queue(self):
        with tempfile.TemporaryDirectory() as root, patch.object(db, 'DB_FILE', root+'/test.db'), patch.dict(os.environ, {}, clear=True):
            db.init_db()
            db.save_lead('Private', 'old@example.org', 'no backfill')
            os.environ.update(ATLAS_TOKEN='x'*32, ATLAS_URL='https://example.org')
            db.save_lead('New', 'user@example.org', 'Brief')
            client = Mock()
            client.post.side_effect = TimeoutError
            atlas.deliver(client, os.environ['ATLAS_URL'], os.environ['ATLAS_TOKEN'])
            payload = client.post.call_args.kwargs['json']
            self.assertEqual(payload['name'], 'New')
            with sqlite3.connect(db.DB_FILE) as conn:
                self.assertEqual(conn.execute('select attempts from atlas_queue').fetchall(), [(1,)])
                conn.execute('update atlas_queue set due=0')
            client.post.side_effect = None
            client.post.return_value.json.return_value = {'received': payload['event']}
            atlas.deliver(client, os.environ['ATLAS_URL'], os.environ['ATLAS_TOKEN'])
            self.assertEqual(client.post.call_count, 2)
            self.assertEqual(conn.execute('select count(*) from atlas_queue').fetchone()[0], 0)
            conn.close()
