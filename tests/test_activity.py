from faraz_honar.core import activity


def test_activity_board_tracks_and_clears():
    activity.set_activity("k", "first")
    activity.set_activity("k", "second")
    rows = [r for r in activity.snapshot() if r[0] == "k"]
    assert rows and rows[0][1] == "second"
    activity.clear_activity("k")
    assert not [r for r in activity.snapshot() if r[0] == "k"]


def test_reference_status_includes_the_catalog_scan():
    import asyncio

    from faraz_honar.telegram_bot import handlers

    activity.set_activity("scan:digikala", "SCANPAGE")
    activity.set_activity("reference:digikala", "REFJOB")
    text = asyncio.run(handlers._render_reference_status(None))
    assert "REFJOB" in text and "SCANPAGE" in text
    activity.clear_activity("reference:digikala")
    activity.clear_activity("scan:digikala")


def test_network_probe_reports_dns_failure(monkeypatch):
    import socket

    from faraz_honar.telegram_bot import handlers

    def boom(*a, **k):
        raise socket.gaierror("no dns")

    monkeypatch.setattr(socket, "create_connection", boom)
    assert "DNS" in handlers._probe_host("example.invalid")
