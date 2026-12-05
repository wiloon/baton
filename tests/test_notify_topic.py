"""[telegram] message_thread_id (#447): config -> sender, validation, and a rejected topic send.
The session is bound from a real config.toml through baton.config.load."""
from conftest import DAILY
from dataclasses import replace
import urllib.parse

import pytest

from baton import bootstrap, notify, session
from baton.config import load
from conftest import full_text
from test_notify import PNG, Telegram, log, telegram  # noqa: F401  (the fixture)


def bound(tmp_path, monkeypatch, line=""):
    """A session from a config.toml with [telegram] (and LINE under it), HOME's telegram.env."""
    home = tmp_path / "home"
    source = tmp_path / "config.toml"
    source.write_text(full_text() + f'\n[telegram]\nenv_file = "~/.config/baton/telegram.env"\n{line}\n')
    config = load(source, home=home)
    config = replace(config, paths=replace(config.paths, logs=tmp_path / "logs", ctx=tmp_path / "ctx"))
    (tmp_path / "logs").mkdir(exist_ok=True)
    current = session.create(config, {"HOME": str(home)})
    monkeypatch.setattr(session, "resolve", lambda value=None: value or current)
    return config


def test_the_key_is_parsed(tmp_path, monkeypatch):
    assert bound(tmp_path, monkeypatch, "message_thread_id = 2").telegram.message_thread_id == 2
    assert bound(tmp_path, monkeypatch).telegram.message_thread_id is None


def test_notify_carries_the_topic_only_when_configured(telegram, tmp_path, monkeypatch):
    bound(tmp_path, monkeypatch, "message_thread_id = 2")
    notify.notify("title", "text")
    assert urllib.parse.parse_qs(telegram.requests[0][1].decode())["message_thread_id"] == ["2"]
    bound(tmp_path, monkeypatch)
    notify.notify("title", "text")
    assert "message_thread_id" not in urllib.parse.parse_qs(telegram.requests[1][1].decode())
    assert urllib.parse.parse_qs(telegram.requests[1][1].decode()) == {
        "chat_id": ["42"], "text": ["baton [acme/app]: title\ntext"], "disable_web_page_preview": ["true"]}


@pytest.mark.parametrize("names, method", [(["01-a.png"], "sendPhoto"), (["01-a.png", "02-b.png"], "sendMediaGroup")])
def test_shots_carry_the_topic_only_when_configured(telegram, tmp_path, monkeypatch, names, method):
    for name in names:
        (tmp_path / "ctx" / "acme" / "app" / "pr-7-shots").mkdir(parents=True, exist_ok=True)
        (tmp_path / "ctx" / "acme" / "app" / "pr-7-shots" / name).write_bytes(PNG)
    bound(tmp_path, monkeypatch, "message_thread_id = 2")
    notify.send_shots("7", left=["x"])
    bound(tmp_path, monkeypatch)
    notify.send_shots("7", left=["x"])
    assert [telegram.method(0), telegram.method(1)] == [method, method]
    assert telegram.form(0)["message_thread_id"] == "2"
    assert "message_thread_id" not in telegram.form(1)


def test_a_rejected_topic_is_retried_with_it_and_logged_once(telegram, tmp_path, monkeypatch):
    bound(tmp_path, monkeypatch, "message_thread_id = 2")
    telegram.fail = [503, 400]
    notify.notify("title")
    assert len(telegram.requests) == 2
    for _, data, _, _ in telegram.requests:
        assert urllib.parse.parse_qs(data.decode())["message_thread_id"] == ["2"]
    raw = (tmp_path / "logs" / DAILY).read_text()
    assert log(tmp_path).count("Telegram sendMessage: HTTP 400 for message_thread_id 2") == 1
    assert "notify failed" not in log(tmp_path)
    assert "test-secret" not in raw and "api.telegram.org" not in raw


def test_a_rejection_without_the_key_logs_nothing_extra(telegram, tmp_path, monkeypatch):
    bound(tmp_path, monkeypatch)
    telegram.fail = [400]
    notify.notify("title")
    assert log(tmp_path) == ["title"]


@pytest.mark.parametrize("line", ["message_thread_id = 0", "message_thread_id = -1", "message_thread_id = true",
                                  "message_thread_id = 2.0", 'message_thread_id = "2"'])
def test_validate_rejects_a_bad_topic(tmp_path, capsys, line):
    source = tmp_path / "config.toml"
    source.write_text((full_text() + f'\n[telegram]\nenv_file = "~/t.env"\n{line}\n').replace("~/", str(tmp_path) + "/"))
    assert bootstrap.main(["--config", str(source), "--validate"]) == 2
    assert "telegram.message_thread_id" in capsys.readouterr().err


def test_validate_accepts_a_topic(tmp_path):
    source = tmp_path / "config.toml"
    source.write_text((full_text() + '\n[telegram]\nenv_file = "~/t.env"\nmessage_thread_id = 2\n').replace("~/", str(tmp_path) + "/"))
    assert bootstrap.main(["--config", str(source), "--validate"]) == 0
