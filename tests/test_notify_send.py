"""notify.send: an explicit config and repository name, no bound session (#468)."""
from conftest import DAILY
from dataclasses import replace
import urllib.parse

from baton import config as baton_config, notify, session
from test_notify import Telegram
from test_repos import TWO

TELEGRAM = '\n[telegram]\nenv_file = "~/.config/baton/telegram.env"\nmessage_thread_id = 7\n'


def explicit(tmp_path, monkeypatch, extra=""):
    """A two-repository config whose logs are tmp_path/logs; no session is bound."""
    home = tmp_path / "home"
    env = home / ".config" / "baton"
    env.mkdir(parents=True)
    (env / "telegram.env").write_text("TELEGRAM_BOT_TOKEN=abc\nTELEGRAM_CHAT_ID=42\n")
    (env / "telegram.env").chmod(0o600)
    source = tmp_path / "config.toml"
    source.write_text(TWO + extra)
    config = baton_config.load(source, home=home)
    (tmp_path / "logs").mkdir(exist_ok=True)
    config = replace(config, paths=replace(config.paths, logs=tmp_path / "logs"))

    def unbound(value=None):
        raise AssertionError("send must not resolve the session")
    monkeypatch.setattr(session, "resolve", unbound)
    fake = Telegram()
    monkeypatch.setattr(notify.urllib.request, "urlopen", fake.urlopen)
    monkeypatch.setattr(notify.time, "sleep", lambda seconds: None)
    return config, fake


def logged(tmp_path):
    return [line.split(" ", 2)[2] for line in (tmp_path / "logs" / DAILY).read_text().splitlines()]


def test_send_posts_for_the_named_repository_with_the_topic(tmp_path, monkeypatch):
    config, fake = explicit(tmp_path, monkeypatch, TELEGRAM)
    assert notify.send(config, "acme/shop", "title", "body") is True
    url, data, _, timeout = fake.requests[0]
    assert url == "https://api.telegram.org/botabc/sendMessage" and timeout == 15
    assert urllib.parse.parse_qs(data.decode()) == {
        "chat_id": ["42"], "text": ["baton [acme/shop]: title\nbody"], "disable_web_page_preview": ["true"],
        "message_thread_id": ["7"]}
    assert logged(tmp_path) == ["[acme/shop] title | body"]


def test_send_strict_counts_an_http_error_as_undelivered(tmp_path, monkeypatch):
    config, fake = explicit(tmp_path, monkeypatch, TELEGRAM)
    fake.fail = [400, 400, 400]
    assert notify.send(config, "acme/shop", "title", strict=True) is False
    assert logged(tmp_path) == ["[acme/shop] title", "[acme/shop] notify failed"]


def test_send_without_telegram_only_logs(tmp_path, monkeypatch):
    config, fake = explicit(tmp_path, monkeypatch)
    assert notify.send(config, "acme/shop", "title", "body") is True
    assert fake.requests == [] and logged(tmp_path) == ["[acme/shop] title | body"]


def test_the_supervisor_default_notifier_delivers_for_a_repository_removed_from_the_config(tmp_path, monkeypatch):
    from baton import serve
    config, fake = explicit(tmp_path, monkeypatch, TELEGRAM)
    supervisor = serve.Supervisor(config.source)   # notifier=None: the production default, Supervisor.send
    supervisor.config = config
    supervisor.notify("acme/gone", "failing", "exited 1")
    supervisor.outbox.join()
    [(url, data, _, _)] = fake.requests
    assert urllib.parse.parse_qs(data.decode())["text"] == ["baton [acme/gone]: failing\nexited 1"]
    assert logged(tmp_path) == ["[acme/gone] failing | exited 1"]
