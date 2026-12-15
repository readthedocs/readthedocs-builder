"""Tests for the API v2 HTTP client."""

import socket
import threading

import pytest
import requests

from builder.api_client import setup_api


@pytest.fixture
def silent_server():
    """A server that accepts connections and never answers them."""
    server = socket.socket()
    server.bind(("127.0.0.1", 0))
    server.listen()
    connections = []

    def accept():
        while True:
            try:
                connection, _ = server.accept()
            except OSError:
                return
            connections.append(connection)

    threading.Thread(target=accept, daemon=True).start()
    yield f"http://127.0.0.1:{server.getsockname()[1]}"
    server.close()
    for connection in connections:
        connection.close()


def test_request_times_out_when_the_api_never_answers(silent_server):
    api = setup_api(
        api_url=silent_server,
        build_api_key="key",
        timeout_seconds=0.2,
        retries=0,
    )
    outcome = {}

    def patch_command():
        try:
            api.command(1).patch({"output": "output"})
        except Exception as exc:
            outcome["exception"] = exc

    # Run in a thread so a missing timeout fails the test instead of hanging it.
    thread = threading.Thread(target=patch_command, daemon=True)
    thread.start()
    thread.join(timeout=5)

    assert not thread.is_alive(), "The request never timed out."
    assert isinstance(outcome["exception"], requests.exceptions.ConnectionError)
