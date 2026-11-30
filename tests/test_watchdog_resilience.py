from dataclasses import replace
from threading import Event, Thread
import os
import time

from fastapi.testclient import TestClient
from watchport.sessions import State
from test_admission_lifecycle import acknowledge, post_start, running


def wait_for(predicate, timeout=6.0):
    end = time.time() + timeout
    while time.time() < end:
        if predicate():
            return True
        time.sleep(0.05)
    return predicate()


def start_stream(client, state, session):
    response = post_start(client, session)
    assert response.status_code == 200
    assert state['adapter'].grant_for(session.token) is not None


def test_watchdog_keeps_revoking_after_a_transient_audit_write_failure(tmp_path):
    """A one-off audit log write error (for example a full disk) must not stop the watchdog."""
    app, state, first = running(tmp_path)
    second = state['sessions'].create()
    audit_path = state['settings'].data_dir / 'audit.jsonl'
    stop = Event()
    with TestClient(app, base_url='https://desktop.example.ts.net:8443') as client:
        state['indicator'].heartbeat()
        thread = Thread(target=acknowledge, args=(state['indicator'], stop))
        thread.start()
        try:
            start_stream(client, state, first)
            audit_path.touch()
            os.chmod(audit_path, 0o444)          # real OSError on the next audit write
            first.expires_at = time.time() - 1   # watchdog must revoke the first stream
            wait_for(lambda: first.state == State.CLOSED)
            os.chmod(audit_path, 0o644)          # the transient fault is gone
            client.cookies.clear()
            # Admission may stay closed for a few seconds while the watchdog recovers.
            assert wait_for(lambda: post_start(client, second).status_code == 200, timeout=15)
            assert state['adapter'].grant_for(second.token) is not None
            second.expires_at = time.time() - 1  # a healthy watchdog must revoke this too
            ok = wait_for(lambda: second.state == State.CLOSED)
            assert ok
            assert state['indicator'].viewer_count() == 0
        finally:
            os.chmod(audit_path, 0o644)
            stop.set()
            thread.join()
