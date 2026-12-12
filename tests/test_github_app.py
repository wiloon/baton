"""GitHub App key validation and installation-token minting (#882) against a fake GitHub API."""
import base64
import json
import os
import shutil
import subprocess
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from baton.github_app import AppTokens, GitHubAppError

ROOT = Path(__file__).resolve().parents[1]
TEXT = (ROOT / 'config.example.toml').read_text()
REPO = 'acme/app'
OTHER = 'rival/app'


def openssl(*args):
    subprocess.run(['openssl', *args], check=True, capture_output=True, stdin=subprocess.DEVNULL)


@pytest.fixture(scope='module')
def keys(tmp_path_factory):
    root = tmp_path_factory.mktemp('keys')
    rsa, ec, locked, public = (root / n for n in ('rsa.pem', 'ec.pem', 'locked.pem', 'public.pem'))
    openssl('genpkey', '-algorithm', 'RSA', '-pkeyopt', 'rsa_keygen_bits:2048', '-out', str(rsa))
    openssl('genpkey', '-algorithm', 'EC', '-pkeyopt', 'ec_paramgen_curve:P-256', '-out', str(ec))
    openssl('pkey', '-in', str(rsa), '-aes256', '-passout', 'pass:hunter2', '-out', str(locked))
    openssl('pkey', '-in', str(rsa), '-pubout', '-out', str(public))
    return {'rsa': rsa, 'ec': ec, 'locked': locked, 'public': public}


def key_copy(keys, tmp_path, name='rsa', mode=0o600, where='keys'):
    target = tmp_path / where / 'app.pem'
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy(keys[name], target)
    target.chmod(mode)
    return target


def b64decode(text):
    return base64.urlsafe_b64decode(text + '=' * (-len(text) % 4))


class FakeGitHub:
    """A local GitHub API: installations by repository, token mode "ok" | "reset" | "drip" | status."""

    def __init__(self, public, tmp):
        self.public, self.tmp = public, tmp
        self.installations = {REPO: 11, OTHER: 22}
        self.requests = []   # (method, path, body)
        self.jwt_ok = []
        self.mode = 'ok'
        self.lifetime = timedelta(hours=1)
        self.drip_until = 0
        self.body = None     # replaces the token success body when set
        self.count = 0
        self.server = ThreadingHTTPServer(('127.0.0.1', 0), self.handler())
        self.url = f'http://127.0.0.1:{self.server.server_port}'
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def verify(self, header):
        head, body, signature = header.removeprefix('Bearer ').split('.')
        (self.tmp / 'sig').write_bytes(b64decode(signature))
        result = subprocess.run(['openssl', 'dgst', '-sha256', '-verify', str(self.public), '-signature',
                                 str(self.tmp / 'sig')], input=f'{head}.{body}'.encode(), capture_output=True)
        claims = json.loads(b64decode(body))
        return (result.returncode == 0 and json.loads(b64decode(head))['alg'] == 'RS256'
                and claims['iss'] == 424242 and claims['exp'] > time.time())

    def handler(self):
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def reply(self, status, payload):
                data = json.dumps(payload).encode()
                self.send_response(status)
                self.send_header('Content-Length', str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def handle_any(self):
                length = int(self.headers.get('Content-Length') or 0)
                body = json.loads(self.rfile.read(length)) if length else None
                fake.requests.append((self.command, self.path, body))
                fake.jwt_ok.append(fake.verify(self.headers['Authorization']))
                if self.command == 'GET':
                    repo = self.path.removeprefix('/repos/').removesuffix('/installation')
                    if repo in fake.installations:
                        return self.reply(200, {'id': fake.installations[repo]})
                    return self.reply(404, {'message': 'Not Found'})
                if fake.mode == 'reset':
                    self.connection.close()
                    return
                if fake.mode == 'drip':
                    self.send_response(201)
                    self.send_header('Content-Length', '100000')
                    self.end_headers()
                    try:
                        while time.monotonic() < fake.drip_until:
                            self.wfile.write(b' ' * 10)
                            self.wfile.flush()
                            time.sleep(0.02)
                    except OSError:
                        pass
                    return
                if fake.mode != 'ok':
                    return self.reply(int(fake.mode), {'message': 'secret-reason'})
                fake.count += 1
                expires = (datetime.now(timezone.utc) + fake.lifetime).strftime('%Y-%m-%dT%H:%M:%SZ')
                return self.reply(201, fake.body if fake.body is not None else
                                  {'token': f'ghs_secret{fake.count}', 'expires_at': expires})

            do_GET = do_POST = handle_any

        return Handler


@pytest.fixture
def github(keys, tmp_path):
    fake = FakeGitHub(keys['public'], tmp_path)
    yield fake
    fake.server.shutdown()


@pytest.fixture
def tokens(github, keys, tmp_path):
    def make(installation_id=None, key=None):
        return AppTokens(424242, key or key_copy(keys, tmp_path), installation_id, api_url=github.url)
    return make


def soon(seconds=10):
    return time.monotonic() + seconds


def posts(github):
    return [r for r in github.requests if r[0] == 'POST']


def test_minting_signs_a_jwt_looks_the_installation_up_and_limits_the_token_to_one_repository(github, tokens):
    assert tokens().token(REPO, soon()) == 'ghs_secret1'
    assert github.requests == [('GET', '/repos/acme/app/installation', None),
                               ('POST', '/app/installations/11/access_tokens', {'repositories': ['app']})]
    assert github.jwt_ok == [True, True]


def test_a_configured_installation_id_that_matches_the_lookup_mints(github, tokens):
    assert tokens(installation_id=11).token(REPO, soon()) == 'ghs_secret1'


def test_a_configured_installation_id_the_lookup_does_not_return_mints_nothing(github, tokens):
    app = tokens(installation_id=22)   # the fake serves rival/app under 22, not acme/app
    with pytest.raises(GitHubAppError, match='installation_id') as error:
        app.token(REPO, soon())
    assert posts(github) == [] and app._tokens == {} and app._installations == {}
    assert REPO in str(error.value)


def test_a_second_call_within_the_token_life_makes_no_request(github, tokens):
    app = tokens()
    first = app.token(REPO, soon())
    count = len(github.requests)
    assert app.token(REPO, soon()) == first and len(github.requests) == count


def test_a_token_close_to_expiry_or_dropped_is_minted_again(github, tokens):
    app = tokens()
    github.lifetime = timedelta(seconds=30)   # inside the refresh margin
    assert app.token(REPO, soon()) == 'ghs_secret1'
    assert app.token(REPO, soon()) == 'ghs_secret2'
    github.lifetime = timedelta(hours=1)
    assert app.token(REPO, soon()) == 'ghs_secret3'
    assert app.token(REPO, soon()) == 'ghs_secret3'
    app.drop(REPO)
    assert app.token(REPO, soon()) == 'ghs_secret4'


def test_a_token_is_never_returned_for_another_repository(github, tokens):
    app = tokens()
    mine, theirs = app.token(REPO, soon()), app.token(OTHER, soon())
    assert mine != theirs
    assert app.token(REPO, soon()) == mine and app.token(OTHER, soon()) == theirs
    assert [r[2] for r in posts(github)] == [{'repositories': ['app']}] * 2
    assert [r[1] for r in posts(github)] == ['/app/installations/11/access_tokens',
                                             '/app/installations/22/access_tokens']


@pytest.mark.parametrize('mode', ['403', '401', '500'])
def test_a_rejected_mint_raises_with_the_status_and_caches_nothing(github, tokens, mode):
    github.mode = mode
    app = tokens()
    with pytest.raises(GitHubAppError) as error:
        app.token(REPO, soon())
    assert error.value.status == int(mode) and 'secret-reason' not in str(error.value)
    assert app._tokens == {}


def test_a_failed_lookup_raises_with_the_status(github, tokens):
    github.installations.clear()
    with pytest.raises(GitHubAppError) as error:
        tokens().token(REPO, soon())
    assert error.value.status == 404 and posts(github) == []


def test_a_connection_reset_raises_the_typed_error(github, tokens):
    github.mode = 'reset'
    app = tokens()
    with pytest.raises(GitHubAppError) as error:
        app.token(REPO, soon())
    assert error.value.status is None and app._tokens == {}


@pytest.mark.parametrize('body', [{'token': 'ghs_leaky'}, {'expires_at': '2999-01-01T00:00:00Z'},
                                  {'token': '', 'expires_at': '2999-01-01T00:00:00Z'},
                                  {'token': 'ghs_leaky', 'expires_at': 'soon'}, ['ghs_leaky']])
def test_a_malformed_success_response_raises_and_caches_nothing(github, tokens, body):
    github.body = body
    app = tokens()
    with pytest.raises(GitHubAppError) as error:
        app.token(REPO, soon())
    assert 'ghs_leaky' not in str(error.value) and app._tokens == {}


def test_an_unreadable_key_and_a_wrong_mode_raise_without_key_text(github, keys, tokens, tmp_path):
    for key in (tmp_path / 'absent.pem', key_copy(keys, tmp_path, mode=0o640),
                key_copy(keys, tmp_path, 'ec', where='ec')):
        with pytest.raises(GitHubAppError) as error:
            tokens(key=key).token(REPO, soon())
        assert str(key) in str(error.value) and 'PRIVATE' not in str(error.value)
    assert github.requests == []


def test_a_passed_deadline_raises_and_caches_nothing(github, tokens):
    app = tokens()
    with pytest.raises(GitHubAppError, match='deadline'):
        app.token(REPO, time.monotonic() - 1)
    assert github.requests == [] and app._tokens == {}


def test_a_response_still_arriving_at_the_deadline_is_cut_off_and_not_cached(github, tokens):
    app = tokens()
    github.mode = 'drip'
    github.drip_until = time.monotonic() + 5   # the fake keeps sending long after the deadline
    started = time.monotonic()
    with pytest.raises(GitHubAppError, match='deadline'):
        app.token(REPO, started + 1)
    assert 0.9 < time.monotonic() - started < 2 and time.monotonic() < github.drip_until
    assert app._tokens == {}
    github.mode = 'ok'
    assert app.token(REPO, soon()) == 'ghs_secret1'
    assert len(posts(github)) == 2


def run_validate(tmp_path, key_file, extra='', bot='baton-runner[bot]'):
    home = tmp_path / 'home'
    home.mkdir(exist_ok=True)
    (tmp_path / 'config.toml').write_text(
        TEXT + f'\n[github_app]\napp_id = 424242\nkey_file = "{key_file}"\nbot_login = "{bot}"\n{extra}')
    return subprocess.run([sys.executable, '-m', 'baton', '--validate', '--config', str(tmp_path / 'config.toml')],
                          cwd=ROOT, capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=60,
                          env={**os.environ, 'HOME': str(home)})


def test_validate_accepts_a_config_without_an_app_section_and_the_example(tmp_path):
    (tmp_path / 'config.toml').write_text(TEXT)
    result = subprocess.run([sys.executable, '-m', 'baton', '--validate', '--config', str(tmp_path / 'config.toml')],
                            cwd=ROOT, capture_output=True, text=True, env={**os.environ, 'HOME': str(tmp_path)})
    assert result.returncode == 0 and result.stdout == 'Configuration valid\n'


def test_validate_accepts_a_valid_unencrypted_rsa_key(keys, tmp_path):
    result = run_validate(tmp_path, key_copy(keys, tmp_path), 'installation_id = 11\n')
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize('case', ['missing', 'directory', 'mode', 'ec', 'locked', 'worktrees', 'clones'])
def test_validate_rejects_an_unusable_key_naming_the_file_without_key_text(keys, tmp_path, case):
    home = tmp_path / 'home'
    key = {'missing': tmp_path / 'absent.pem', 'directory': tmp_path,
           'mode': key_copy(keys, tmp_path, mode=0o644), 'ec': key_copy(keys, tmp_path, 'ec'),
           'locked': key_copy(keys, tmp_path, 'locked'),
           'worktrees': key_copy(keys, home, where='baton/worktrees/acme/app'),
           'clones': key_copy(keys, home, where='baton/repos')}[case]
    started = time.monotonic()
    result = run_validate(tmp_path, key)
    assert result.returncode == 2 and str(key) in result.stderr
    assert 'PRIVATE KEY' not in result.stderr + result.stdout and 'hunter2' not in result.stderr
    assert time.monotonic() - started < 30


def test_validate_rejects_a_key_reached_through_a_symlink_into_a_worktree(keys, tmp_path):
    inside = key_copy(keys, tmp_path / 'home', where='baton/worktrees/x')
    link = tmp_path / 'link.pem'
    link.symlink_to(inside)
    assert run_validate(tmp_path, link).returncode == 2


@pytest.mark.parametrize('extra, bot', [('', 'x'), ('installation_id = 0\n', 'baton[bot]')])
def test_validate_rejects_a_bad_app_field(keys, tmp_path, extra, bot):
    result = run_validate(tmp_path, key_copy(keys, tmp_path), extra, bot)
    assert result.returncode == 2 and 'github_app' in result.stderr
