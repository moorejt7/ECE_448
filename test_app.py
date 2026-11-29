import io
import json
import os
import unittest
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from PIL import Image
import app as server


class AppTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(dir=Path(__file__).parent)
        self.addCleanup(self.directory.cleanup)
        server.app.config.update(TESTING=True, RATE_LIMIT_ENABLED=False, DATABASE=str(Path(self.directory.name) / 'test.sqlite3'))
        self.client = server.app.test_client()
        self.register('alice')
        self.pet_id = self.add_pet('Fido')

    def token(self, client=None):
        client = client or self.client
        with client.session_transaction() as state:
            return state.get('csrf_token', '')

    def register(self, username, client=None):
        client = client or self.client
        client.get('/register')
        return client.post('/register', data={'username': username, 'password': 'password12345',
            'confirm_password': 'password12345', 'csrf_token': self.token(client)}, follow_redirects=True)

    def logout(self):
        return self.client.post('/logout', data={'csrf_token': self.token()}, follow_redirects=True)

    def add_pet(self, name, client=None):
        client = client or self.client
        response = client.post('/pets', data={'name': name, 'csrf_token': self.token(client)})
        self.assertEqual(response.status_code, 302)
        return int(response.location.split('pet_id=')[1])

    def upload(self, data=None, pet_id=None, client=None):
        client = client or self.client
        if data is None:
            buffer = io.BytesIO()
            Image.new('RGB', (10, 10)).save(buffer, format='PNG')
            data = buffer.getvalue()
        return client.post('/', data={'image': (io.BytesIO(data), 'photo.png'),
            'pet_id': self.pet_id if pet_id is None else pet_id,
            'csrf_token': self.token(client)}, follow_redirects=True)

    def test_home(self):
        self.assertEqual(self.client.get('/').status_code, 200)

    def test_browser_hides_legacy_json_and_preserves_encrypted_model_context(self):
        from cryptography.fernet import Fernet
        cipher = Fernet(Fernet.generate_key())
        cases = [
            ('Visible explanation\n```json\n{"private_result":42}\n```', 'Visible explanation'),
            ('Visible explanation [{"private_result":42}]\n{"previous_results":[]}', 'Visible explanation'),
            ('{"analysis":"Visible explanation","private_result":42}', 'Visible explanation'),
            ('{"private_result":42}', 'No written explanation was provided.'),
            ('Visible explanation [The response was cut short.]', 'Visible explanation [The response was cut short.]'),
        ]
        with patch.dict(server.app.config, {'DATA_CIPHER': cipher}):
            for answer, visible in cases:
                with self.subTest(answer=answer):
                    with server.app.app_context():
                        db = server.get_db()
                        with db:
                            db.execute('DELETE FROM responses')
                            db.execute('INSERT INTO responses (user_id, pet_id, answer, json_data, encrypted) VALUES (1, ?, ?, ?, 1)',
                                       (self.pet_id, server.protect_text(answer), server.protect_text('{"private_result":42}')))
                    page = self.client.get('/').data
                    self.assertIn(visible.encode(), page)
                    self.assertNotIn(b'private_result', page)
                    self.assertNotIn(b'previous_results', page)
                    self.assertNotIn(b'```', page)
                    with server.app.app_context():
                        db = server.get_db()
                        stored = db.execute('SELECT answer, encrypted FROM responses').fetchone()
                        self.assertEqual(server.reveal_text(stored['answer'], stored['encrypted']), answer)
                        context = json.loads(server.recent_json_context(db, 1, self.pet_id))
                        self.assertEqual(context['previous_results'][0]['result'], {'private_result': 42})

    def test_missing_file(self):
        self.assertEqual(self.client.post('/', data={'csrf_token': self.token()}).status_code, 400)

    def test_invalid_file(self):
        self.assertEqual(self.upload(b'not an image').status_code, 400)

    @patch.dict(os.environ, {'OPENAI_API_KEY': ''})
    def test_blank_key(self):
        response = self.upload()
        self.assertEqual(response.status_code, 503)
        self.assertIn(b'Add OPENAI_API_KEY', response.data)

    @patch.dict(os.environ, {'OPENAI_API_KEY': 'test-key'})
    @patch('app.OpenAI')
    def test_success_and_html_escaping(self, mock_openai):
        create = mock_openai.return_value.__enter__.return_value.responses.create
        create.return_value = SimpleNamespace(output_text='<script>alert(1)</script>', status='completed')
        response = self.upload()
        self.assertEqual(response.status_code, 200)
        self.assertIn(b'&lt;script&gt;', response.data)
        call = create.call_args.kwargs
        self.assertEqual(call['input'][0]['content'][0]['text'], server.PROMPT)
        self.assertEqual(json.loads(call['input'][0]['content'][1]['text']), {'previous_results': []})
        self.assertTrue(call['input'][0]['content'][2]['image_url'].startswith('data:image/jpeg;base64,'))
        self.assertFalse(call['store'])

    @patch.dict(os.environ, {'OPENAI_API_KEY': 'test-key'})
    @patch('app.OpenAI')
    def test_network_error(self, mock_openai):
        create = mock_openai.return_value.__enter__.return_value.responses.create
        create.side_effect = server.APIConnectionError(request=None)
        response = self.upload()
        self.assertEqual(response.status_code, 502)
        self.assertIn(b'Could not reach OpenAI', response.data)

    def test_oversized_request(self):
        response = self.client.post('/', data=b'x' * (12 * 1024 * 1024), content_type='application/octet-stream')
        self.assertEqual(response.status_code, 413)

    def test_auth_required_and_logout(self):
        self.logout()
        self.assertEqual(self.client.get('/').location, '/login')
        self.assertEqual(self.client.post('/').location, '/login')

    def test_password_hash_and_login(self):
        with server.app.app_context():
            row = server.get_db().execute('SELECT * FROM users').fetchone()
            self.assertNotEqual(row['password_hash'], 'password12345')
            self.assertTrue(server.check_password_hash(row['password_hash'], 'password12345'))
        self.logout()
        bad = self.client.post('/login', data={'username': 'alice', 'password': 'wrong', 'csrf_token': self.token()})
        self.assertEqual(bad.status_code, 401)
        good = self.client.post('/login', data={'username': 'ALICE', 'password': 'password12345', 'csrf_token': self.token()}, follow_redirects=True)
        self.assertIn(b'Signed in as', good.data)

    def test_duplicate_and_invalid_registration(self):
        response = self.register('ALICE')
        self.assertEqual(response.status_code, 400)
        self.assertIn(b'already taken', response.data)
        response = self.register("bad'name")
        self.assertEqual(response.status_code, 400)

    def test_csrf_rejected(self):
        self.assertEqual(self.client.post('/logout').status_code, 400)
        self.assertEqual(self.client.post('/').status_code, 400)
        self.assertEqual(self.client.post('/register', data={'csrf_token': 'wrong'}).status_code, 400)

    @patch.dict(os.environ, {'OPENAI_API_KEY': 'test-key'})
    @patch('app.OpenAI')
    def test_history_persistence_order_limit_and_isolation(self, mock_openai):
        create = mock_openai.return_value.__enter__.return_value.responses.create
        for number in range(4):
            create.return_value = SimpleNamespace(output_text=f'Result-{number}', status='completed')
            self.assertEqual(self.upload().status_code, 200)
        self.logout()
        self.client.post('/login', data={'username': 'alice', 'password': 'password12345', 'csrf_token': self.token()})
        page = self.client.get('/').data
        self.assertNotIn(b'Result-0', page)
        self.assertLess(page.index(b'Result-3'), page.index(b'Result-2'))
        self.assertLess(page.index(b'Result-2'), page.index(b'Result-1'))
        with server.app.app_context():
            self.assertEqual(server.get_db().execute('SELECT count(*) FROM responses').fetchone()[0], 4)
        other = server.app.test_client()
        other_page = self.register('bob', other)
        self.assertNotIn(b'Result-', other_page.data)
        self.assertIn(b'Add your first pet', other_page.data)

    @patch.dict(os.environ, {'OPENAI_API_KEY': 'test-key'})
    @patch('app.OpenAI')
    def test_pet_history_isolation_and_delete(self, mock_openai):
        create = mock_openai.return_value.__enter__.return_value.responses.create
        create.return_value = SimpleNamespace(output_text='Fido only', status='completed')
        self.upload()
        cat_id = self.add_pet('Mittens')
        create.return_value = SimpleNamespace(output_text='Mittens only', status='completed')
        self.upload(pet_id=cat_id)
        cat_page = self.client.get(f'/?pet_id={cat_id}').data
        self.assertIn(b'Mittens only', cat_page)
        self.assertNotIn(b'Fido only', cat_page)
        dog_page = self.client.get(f'/?pet_id={self.pet_id}').data
        self.assertIn(b'Fido only', dog_page)
        self.assertNotIn(b'Mittens only', dog_page)
        response = self.client.post(f'/pets/{cat_id}/delete', data={'csrf_token': self.token()}, follow_redirects=True)
        self.assertEqual(response.status_code, 200)
        with server.app.app_context():
            self.assertEqual(server.get_db().execute('SELECT count(*) FROM responses').fetchone()[0], 1)

    @patch.dict(os.environ, {'OPENAI_API_KEY': 'test-key'})
    @patch('app.OpenAI')
    def test_cannot_use_another_users_pet(self, mock_openai):
        other = server.app.test_client()
        self.register('bob', other)
        other_pet = self.add_pet('Other', other)
        self.assertEqual(self.upload(pet_id=other_pet).status_code, 400)
        self.assertEqual(self.client.post(f'/pets/{other_pet}/delete',
            data={'csrf_token': self.token()}).status_code, 404)
        mock_openai.assert_not_called()

    def test_legacy_history_migration(self):
        with server.app.app_context():
            db = server.get_db()
            with db:
                db.execute('INSERT INTO responses (user_id, answer) VALUES (1, ?)', ('Legacy answer',))
        page = self.client.get('/').data
        self.assertIn(b'Previous uploads', page)
        with server.app.app_context():
            row = server.get_db().execute('SELECT pet_id FROM responses WHERE answer = ?', ('Legacy answer',)).fetchone()
            self.assertIsNotNone(row['pet_id'])
        legacy_page = self.client.get(f'/?pet_id={row["pet_id"]}').data
        self.assertIn(b'Legacy answer', legacy_page)

    @patch.dict(os.environ, {'OPENAI_API_KEY': 'test-key'})
    @patch('app.OpenAI')
    def test_last_30_json_only_with_timestamps_and_pet_isolation(self, mock_openai):
        other_pet = self.add_pet('Mittens')
        with server.app.app_context():
            db = server.get_db()
            with db:
                for number in range(32):
                    answer = f'Explanation {number}\n```json\n{{"disease": "item-{number}"}}\n```'
                    db.execute('INSERT INTO responses (user_id, pet_id, answer, json_data, created_at) '
                               'VALUES (?, ?, ?, ?, ?)',
                               (1, self.pet_id, answer, server.extract_json(answer), '2026-10-13 10:00:00'))
                db.execute('INSERT INTO responses (user_id, pet_id, answer, json_data) VALUES (?, ?, ?, ?)',
                           (1, other_pet, '{"disease":"other-pet"}', '{"disease":"other-pet"}'))
        create = mock_openai.return_value.__enter__.return_value.responses.create
        create.return_value = SimpleNamespace(output_text='Current result\n{"disease":"new"}', status='completed')
        self.upload(pet_id=self.pet_id)
        content = create.call_args.kwargs['input'][0]['content']
        context = json.loads(content[1]['text'])['previous_results']
        self.assertEqual(len(context), 30)
        self.assertEqual(context[0]['result'], {'disease': 'item-2'})
        self.assertEqual(context[-1]['result'], {'disease': 'item-31'})
        self.assertEqual(context[0]['timestamp_utc'], '2026-10-13T10:00:00Z')
        self.assertNotIn('Explanation', content[1]['text'])
        self.assertNotIn('other-pet', content[1]['text'])
        with server.app.app_context():
            row = server.get_db().execute('SELECT json_data FROM responses ORDER BY id DESC LIMIT 1').fetchone()
            self.assertEqual(json.loads(row['json_data']), {'disease': 'new'})

    def test_old_answers_backfill_only_valid_json(self):
        with server.app.app_context():
            db = server.get_db()
            with db:
                db.execute('INSERT INTO responses (user_id, pet_id, answer) VALUES (?, ?, ?)',
                           (1, self.pet_id, 'Text before\n```json\n{"disease": "old"}\n```'))
                db.execute('INSERT INTO responses (user_id, pet_id, answer) VALUES (?, ?, ?)',
                           (1, self.pet_id, 'No JSON here'))
        with server.app.app_context():
            db = server.get_db()
            context = json.loads(server.recent_json_context(db, 1, self.pet_id))['previous_results']
            self.assertEqual(len(context), 1)
            self.assertEqual(context[0]['result'], {'disease': 'old'})
            values = [row[0] for row in db.execute('SELECT json_data FROM responses ORDER BY id')]
            self.assertEqual(values, ['{"disease":"old"}', ''])

    def test_logout_revokes_copied_session(self):
        cookie = self.client.get_cookie('session')
        copied = server.app.test_client()
        copied.set_cookie('session', cookie.value)
        self.assertEqual(copied.get('/').status_code, 200)
        self.logout()
        self.assertEqual(copied.get('/').location, '/login')

    def test_login_rate_limit(self):
        with patch.dict(server.app.config, {'RATE_LIMIT_ENABLED': True}):
            self.logout()
            for _ in range(20):
                response = self.client.post('/login', data={
                    'username': 'nonexistent', 'password': 'invalid', 'csrf_token': self.token()})
                self.assertEqual(response.status_code, 401)
            response = self.client.post('/login', data={
                'username': 'alice', 'password': 'password12345', 'csrf_token': self.token()})
            self.assertEqual(response.status_code, 429)
            self.assertIn(b'Login / credential creation per IP limit reached (20 attempts per 900 seconds)', response.data)
            self.assertIn(f'Retry after {response.headers["Retry-After"]} seconds.'.encode(), response.data)

    def test_invitation_required_and_long_password(self):
        with patch.dict(server.app.config, {'REGISTRATION_CODE': 'test-invitation'}):
            response = self.register('noinvitation')
            self.assertEqual(response.status_code, 400)
            self.assertIn(b'valid access code', response.data)
            response = self.client.post('/register', data={
                'username': 'invited', 'password': 'password12345', 'confirm_password': 'password12345',
                'registration_code': 'test-invitation', 'csrf_token': self.token()}, follow_redirects=True)
            self.assertEqual(response.status_code, 200)

    def test_health_and_security_headers(self):
        response = self.client.get('/health')
        self.assertEqual(response.json, {'status': 'ok'})
        self.assertIn("frame-ancestors 'none'", response.headers['Content-Security-Policy'])
        self.assertNotIn('unsafe-inline', response.headers['Content-Security-Policy'])
        self.assertEqual(response.headers['X-Frame-Options'], 'DENY')
        self.assertEqual(self.client.get('/', headers={'Host': 'untrusted.example'}).status_code, 400)

    @patch.dict(os.environ, {'OPENAI_API_KEY': 'test-key'})
    @patch('app.OpenAI')
    def test_image_quota_stops_api_call(self, mock_openai):
        create = mock_openai.return_value.__enter__.return_value.responses.create
        create.return_value = SimpleNamespace(output_text='{}', status='completed')
        with patch.dict(server.app.config, {'RATE_LIMIT_ENABLED': True, 'IMAGE_DAILY_LIMIT': 1}):
            self.assertEqual(self.upload().status_code, 200)
            self.assertEqual(self.upload().status_code, 429)
        self.assertEqual(create.call_count, 1)

    def test_production_config_requires_volume_and_secrets(self):
        from flask import Flask
        from settings import configure_app
        from cryptography.fernet import Fernet
        with patch.dict(os.environ, {'APP_ENV': 'production', 'RAILWAY_VOLUME_MOUNT_PATH': ''}):
            with self.assertRaises(RuntimeError):
                configure_app(Flask('test-config'))
        settings_env = {'APP_ENV': 'production', 'RAILWAY_VOLUME_MOUNT_PATH': self.directory.name,
                        'APP_DATA_DIR': self.directory.name, 'SECRET_KEY': '0123456789abcdef' * 4,
                        'REGISTRATION_CODE': 'test-code-that-is-long-enough',
                        'DATA_ENCRYPTION_KEY': Fernet.generate_key().decode(),
                        'RAILWAY_PUBLIC_DOMAIN': 'example.up.railway.app'}
        with patch.dict(os.environ, settings_env):
            configured = Flask('test-config')
            configure_app(configured)
            self.assertTrue(configured.config['SESSION_COOKIE_SECURE'])
            self.assertEqual(configured.config['SESSION_COOKIE_NAME'], '__Host-session')
            self.assertIn('example.up.railway.app', configured.config['TRUSTED_HOSTS'])

    @patch.dict(os.environ, {'OPENAI_API_KEY': 'test-key'})
    @patch('app.OpenAI')
    def test_encrypted_history_and_context(self, mock_openai):
        from cryptography.fernet import Fernet
        cipher = Fernet(Fernet.generate_key())
        create = mock_openai.return_value.__enter__.return_value.responses.create
        create.return_value = SimpleNamespace(output_text='Private result {"disease":"private"}', status='completed')
        with patch.dict(server.app.config, {'DATA_CIPHER': cipher}):
            page = self.upload()
            self.assertIn(b'Private result', page.data)
            with server.app.app_context():
                row = server.get_db().execute('SELECT * FROM responses ORDER BY id DESC LIMIT 1').fetchone()
                self.assertEqual(row['encrypted'], 1)
                self.assertNotIn('Private result', row['answer'])
                self.assertNotIn('private', row['json_data'])
            self.upload()
            prior = json.loads(create.call_args.kwargs['input'][0]['content'][1]['text'])
            self.assertEqual(prior['previous_results'][0]['result'], {'disease': 'private'})

    def test_backup_is_consistent_and_does_not_overwrite(self):
        from backup_db import backup_database
        import sqlite3
        source = Path(server.app.config['DATABASE'])
        destination = Path(self.directory.name) / 'backup.sqlite3'
        backup_database(source, destination)
        with sqlite3.connect(destination) as restored:
            self.assertEqual(restored.execute('SELECT count(*) FROM users').fetchone()[0], 1)
            self.assertEqual(restored.execute('SELECT count(*) FROM pets').fetchone()[0], 1)
        restored.close()
        with self.assertRaises(FileExistsError):
            backup_database(source, destination)

    def test_render_config_generated_secrets_and_existing_disk(self):
        import base64
        from flask import Flask
        from settings import configure_app
        generated_secret = base64.b64encode(os.urandom(32)).decode()
        render_env = {'APP_ENV': 'development', 'RENDER': 'true',
                      'RENDER_EXTERNAL_HOSTNAME': 'pets.onrender.com',
                      'RAILWAY_VOLUME_MOUNT_PATH': '', 'RAILWAY_ENVIRONMENT_ID': '',
                      'PERSISTENT_DATA_ROOT': self.directory.name, 'APP_DATA_DIR': self.directory.name,
                      'SECRET_KEY': generated_secret, 'REGISTRATION_CODE': generated_secret,
                      'DATA_ENCRYPTION_KEY': base64.b64encode(os.urandom(32)).decode()}
        with patch.dict(os.environ, render_env):
            configured = Flask('render-config')
            configure_app(configured)
            self.assertTrue(configured.config['PRODUCTION'])
            self.assertTrue(configured.config['SESSION_COOKIE_SECURE'])
            self.assertIn('pets.onrender.com', configured.config['TRUSTED_HOSTS'])
            self.assertNotIn('healthcheck.railway.app', configured.config['TRUSTED_HOSTS'])
            missing = str(Path(self.directory.name) / 'not-mounted')
            with patch.dict(os.environ, {'PERSISTENT_DATA_ROOT': missing, 'APP_DATA_DIR': missing}):
                with self.assertRaises(RuntimeError):
                    configure_app(Flask('render-missing-disk'))
                self.assertFalse(Path(missing).exists())


if __name__ == '__main__':
    unittest.main()
