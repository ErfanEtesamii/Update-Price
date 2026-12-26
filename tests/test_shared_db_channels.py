"""Telegram and Bale share DATA_DIR but each continues only its own work."""
import sqlite3

from faraz_honar.state.db import init_db
from faraz_honar.state.repository import StateRepository
from faraz_honar.update import auto_state_store


def _queue(repo, channel):
    return repo.queue_create(
        platform="basalam", triggered_by="x", chat_id=1, kind="run",
        batch_after=[], product_ids=["p1"], channel=channel,
    )


def test_each_channel_sees_only_its_own_interrupted_runs(tmp_path):
    repo = StateRepository(tmp_path / "state.db")
    telegram, bale = _queue(repo, "telegram"), _queue(repo, "bale")

    assert [q.queue_id for q in repo.list_open_queues("telegram")] == [telegram]
    assert [q.queue_id for q in repo.list_open_queues("bale")] == [bale]


def test_auto_process_state_is_separate_per_channel(tmp_path):
    auto_state_store.save(tmp_path, {"platform": "basalam"}, "bale")

    assert auto_state_store.load(tmp_path, "telegram") is None
    auto_state_store.clear(tmp_path, "telegram")
    assert auto_state_store.load(tmp_path, "bale") == {"platform": "basalam"}


def test_old_database_gets_the_column_and_drops_stale_queues(tmp_path):
    path = tmp_path / "state.db"
    conn = sqlite3.connect(path)
    conn.executescript(
        "CREATE TABLE run_queue (id INTEGER PRIMARY KEY AUTOINCREMENT, platform TEXT NOT NULL,"
        " triggered_by TEXT NOT NULL, chat_id INTEGER, kind TEXT NOT NULL,"
        " batch_after TEXT NOT NULL DEFAULT '[]', created_at TEXT NOT NULL);"
        "INSERT INTO run_queue (platform, triggered_by, chat_id, kind, created_at)"
        " VALUES ('basalam', 'x', 1, 'run', '2026-01-01');"
    )
    conn.close()

    init_db(path)
    repo = StateRepository(path)

    assert repo.list_open_queues() == []
    _queue(repo, "bale")
    init_db(path)  # a second start must not drop current rows
    assert len(repo.list_open_queues("bale")) == 1
