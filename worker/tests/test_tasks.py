import os
import signal
import time
import types

import pytest
import structlog
from structlog.testing import capture_logs

from builder.exceptions import BuildCancelled
from conftest import API_URL
from conftest import JSON
from worker import constants
from worker import tasks
from worker.exceptions import BuildAlreadyFinished
from worker.exceptions import BuildAppError
from worker.exceptions import BuildUserError
from worker.exceptions import PreContainerFailure


@pytest.fixture(autouse=True)
def _no_sync_versions(monkeypatch):
    # ``_prepare_build`` calls ``_sync_versions``, which does real git ls-remote
    # + broker I/O. Neutralize it for the prepare-build tests; its own behavior
    # is covered in ``test_sync_versions.py``.
    monkeypatch.setattr(tasks, "_sync_versions", lambda **kwargs: None)


@pytest.fixture
def fail_build_api(requests_mock):
    """Register the two endpoints ``_fail_build`` hits."""
    requests_mock.post(f"{API_URL}/api/v2/notifications/", status_code=201)
    requests_mock.patch(f"{API_URL}/api/v2/build/42/", status_code=201)
    return requests_mock


def requests_for(requests_mock, method, path):
    """Return the captured requests matching a given method and path."""
    return [
        request
        for request in requests_mock.request_history
        if request.method == method and request.path == path
    ]


@pytest.fixture
def mock_api(requests_mock):
    """
    Serve the build + version endpoints ``_prepare_build`` walks.

    Only the git clone is stubbed by the caller; everything else goes through
    the real API client.
    """

    def _mock(project=None, build=None, version=None):
        project_data = {
            "id": 1,
            "repo": "https://github.com/readthedocs/readthedocs.org.git",
            "clone_token": "",
            "container_mem_limit": None,
            "container_time_limit": None,
            "readthedocs_yaml_path": None,
        }
        project_data.update(project or {})

        build_data = {"id": 42, "version": 10, "commit": "a1b2c3"}
        build_data.update(build or {})

        version_data = {"id": 10, "identifier": "main", "project": project_data}
        version_data.update(version or {})

        # slumber picks its deserializer off Content-Type; without it the
        # response comes back as raw bytes.
        requests_mock.get(f"{API_URL}/api/v2/build/42/", json=build_data, headers=JSON)
        requests_mock.get(f"{API_URL}/api/v2/version/10/", json=version_data, headers=JSON)
        return requests_mock

    return _mock


@pytest.fixture
def prepare_build(api_client, mock_api):
    """Run ``_prepare_build`` against the mocked API."""

    def _prepare(project=None, version=None):
        mock_api(project=project, version=version)

        build, version = tasks._fetch_build(api_client, 42)
        return tasks._prepare_build(api_client=api_client, build=build, version=version)

    return _prepare


def test_prepare_build_falls_back_to_the_default_resources(prepare_build):
    memory, time_limit = prepare_build()

    assert memory == constants.BUILD_MEMORY_LIMIT
    assert time_limit == constants.BUILD_TIME_LIMIT


def test_prepare_build_uses_the_project_resources(prepare_build):
    memory, time_limit = prepare_build(
        project={"container_mem_limit": "2g", "container_time_limit": 600}
    )

    assert memory == "2g"
    assert time_limit == 600


def test_prepare_build_does_not_cap_large_project_resources(prepare_build):
    """We trust container_*_limit; there is no worker-side ceiling."""
    memory, time_limit = prepare_build(
        project={"container_mem_limit": "64g", "container_time_limit": 108000}
    )

    assert memory == "64g"
    assert time_limit == 108000





def test_prepare_build_returns_the_projects_time_limit(prepare_build):
    """
    The limit is returned, not exported.

    It used to be an env var read by a bash watchdog inside the container; the
    worker now arms a SIGALRM around the build instead.
    """
    _, time_limit = prepare_build(project={"container_time_limit": 600})

    assert time_limit == 600





def test_prepare_build_does_not_claim_the_build(prepare_build, requests_mock):
    """Claiming ``Build.builder`` is the container's job — the worker must not."""
    prepare_build()

    assert requests_for(requests_mock, "PATCH", "/api/v2/build/42/") == []











@pytest.fixture
def sync_versions_calls(monkeypatch):
    """Replace ``_sync_versions`` with a spy and return its captured calls."""
    calls = []
    monkeypatch.setattr(tasks, "_sync_versions", lambda **kwargs: calls.append(kwargs))
    return calls


def test_prepare_build_syncs_versions_for_branch_versions(prepare_build, sync_versions_calls):
    prepare_build(version={"type": "branch", "verbose_name": "main"})

    assert len(sync_versions_calls) == 1


def test_prepare_build_skips_syncing_versions_for_external_versions(
    prepare_build, sync_versions_calls
):
    # A PR build can't add or remove tags/branches, so there is nothing to sync.
    prepare_build(version={"type": "external", "verbose_name": "2109", "identifier": "9f4d838"})

    assert sync_versions_calls == []


def test_fetch_build_fails_when_the_build_has_no_version(api_client, requests_mock):
    requests_mock.get(f"{API_URL}/api/v2/build/42/", json={"id": 42}, headers=JSON)

    with pytest.raises(PreContainerFailure) as excinfo:
        tasks._fetch_build(api_client, 42)

    assert excinfo.value.message_id == BuildAppError.GENERIC_WITH_BUILD_ID


def test_fetch_build_fails_when_the_build_does_not_exist(api_client, requests_mock):
    requests_mock.get(f"{API_URL}/api/v2/build/42/", json={}, headers=JSON)

    with pytest.raises(PreContainerFailure) as excinfo:
        tasks._fetch_build(api_client, 42)

    assert excinfo.value.message_id == BuildAppError.GENERIC_WITH_BUILD_ID


def test_fetch_build_raises_cancelled_when_the_build_was_cancelled_while_queued(
    api_client, requests_mock
):
    # A worker started after the revoke was broadcast doesn't know about it
    # (no mingle), so the build's own state is the source of truth.
    requests_mock.get(
        f"{API_URL}/api/v2/build/42/",
        json={"id": 42, "version": 10, "state": "cancelled"},
        headers=JSON,
    )

    with pytest.raises(BuildCancelled):
        tasks._fetch_build(api_client, 42)

    # Stops before the version is fetched.
    assert not requests_for(requests_mock, "GET", "/api/v2/version/10/")


def test_fetch_build_raises_already_finished_when_the_build_already_completed(
    api_client, requests_mock
):
    # A redelivered task for a finished build must not reset or rebuild it.
    requests_mock.get(
        f"{API_URL}/api/v2/build/42/",
        json={"id": 42, "version": 10, "state": "finished"},
        headers=JSON,
    )

    with pytest.raises(BuildAlreadyFinished):
        tasks._fetch_build(api_client, 42)

    assert not requests_for(requests_mock, "GET", "/api/v2/version/10/")


def test_fail_build_reports_the_message_id_from_the_exception(api_client, fail_build_api):
    tasks._fail_build(api_client, 42, PreContainerFailure(BuildUserError.BUILD_OS_REQUIRED))

    posted = requests_for(fail_build_api, "POST", "/api/v2/notifications/")[0].json()
    assert posted["message_id"] == BuildUserError.BUILD_OS_REQUIRED
    assert posted["attached_to"] == "build/42"


def test_fail_build_reports_a_generic_app_error_for_unexpected_exceptions(
    api_client, fail_build_api
):
    tasks._fail_build(api_client, 42, ValueError("boom"))

    posted = requests_for(fail_build_api, "POST", "/api/v2/notifications/")[0].json()
    assert posted["message_id"] == BuildAppError.GENERIC_WITH_BUILD_ID


def test_fail_build_finalizes_the_build_so_it_does_not_stay_triggered(api_client, fail_build_api):
    tasks._fail_build(api_client, 42, PreContainerFailure(BuildUserError.GENERIC))

    patched = requests_for(fail_build_api, "PATCH", "/api/v2/build/42/")[0].json()
    assert patched == {"state": "finished", "success": False, "length": 0}


def test_fail_build_still_patches_when_the_notification_post_fails(api_client, requests_mock):
    """The build must leave ``triggered`` even if the notification POST fails."""
    requests_mock.post(f"{API_URL}/api/v2/notifications/", status_code=500)
    requests_mock.patch(f"{API_URL}/api/v2/build/42/", status_code=201)

    tasks._fail_build(api_client, 42, PreContainerFailure(BuildUserError.GENERIC))

    patched = requests_for(requests_mock, "PATCH", "/api/v2/build/42/")[0].json()
    assert patched == {"state": "finished", "success": False, "length": 0}


def test_fail_build_authenticates_with_the_build_api_key(api_client, fail_build_api):
    tasks._fail_build(api_client, 42, PreContainerFailure(BuildUserError.GENERIC))

    request = requests_for(fail_build_api, "POST", "/api/v2/notifications/")[0]
    assert request.headers["Authorization"] == "Token TOKEN"


def test_cancel_build_finalizes_the_build_as_cancelled(api_client, fail_build_api):
    tasks._cancel_build(api_client, 42)

    posted = requests_for(fail_build_api, "POST", "/api/v2/notifications/")[0].json()
    assert posted["message_id"] == BuildCancelled.CANCELLED_BY_USER

    patched = requests_for(fail_build_api, "PATCH", "/api/v2/build/42/")[0].json()
    assert patched == {"state": "cancelled", "success": False, "length": 0}


def test_cancellation_handlers_raise_build_cancelled():
    """A revoke lands as SIGINT; it must not surface as a KeyboardInterrupt."""
    with pytest.raises(BuildCancelled) as excinfo, tasks._cancellation_handlers():
            os.kill(os.getpid(), signal.SIGINT)

    assert excinfo.value.message_id == BuildCancelled.CANCELLED_BY_USER


def test_cancellation_handlers_are_restored_after_the_task():
    """Otherwise billiard's recycle SIGTERM logs a false cancellation."""
    previous = {sig: signal.getsignal(sig) for sig in (signal.SIGINT, signal.SIGTERM)}

    with tasks._cancellation_handlers():
        assert signal.getsignal(signal.SIGTERM) is not previous[signal.SIGTERM]

    assert {sig: signal.getsignal(sig) for sig in previous} == previous


@pytest.fixture
def consumer():
    """A stand-in for the Celery Consumer that records cancelled queues."""
    cancelled = []
    return types.SimpleNamespace(cancel_task_queue=cancelled.append, cancelled=cancelled)


def test_task_received_cancels_the_queue_consumer(consumer):
    """
    The main process must stop consuming on the first build, or it grabs a
    second one while the instance is already terminating.
    """
    request = types.SimpleNamespace(name=constants.RUN_BUILD_TASK_NAME)

    tasks._on_run_build_received(consumer, request=request)

    assert consumer.cancelled == [constants.RUN_BUILD_TASK_QUEUE]


def test_task_received_keeps_consuming_under_docker_compose(consumer, monkeypatch):
    monkeypatch.setenv("RTD_DOCKER_COMPOSE", "1")
    request = types.SimpleNamespace(name=constants.RUN_BUILD_TASK_NAME)

    tasks._on_run_build_received(consumer, request=request)

    assert consumer.cancelled == []


def test_task_received_ignores_other_tasks(consumer):
    request = types.SimpleNamespace(name="some.other.task")

    tasks._on_run_build_received(consumer, request=request)

    assert consumer.cancelled == []


RELEASE_PATH = "/api/v2/build/42/instance/release/"
POSTRUN_KWARGS = {
    "build_pk": 42,
    "build_api_key": "TOKEN",
    "environment": {"RTD_API_URL": API_URL, "RTD_PRODUCTION_DOMAIN": "readthedocs.org"},
    "no_self_terminate": False,
}


@pytest.fixture
def poweroff(monkeypatch):
    """Record the power-off fallback; the API side is mocked per test."""
    calls = []
    monkeypatch.setattr(tasks.instance, "poweroff", lambda: calls.append("poweroff"))
    return calls


def _postrun(sender_name=constants.RUN_BUILD_TASK_NAME, **overrides):
    sender = types.SimpleNamespace(name=sender_name)
    tasks._on_run_build_postrun(sender, kwargs={**POSTRUN_KWARGS, **overrides})


def _release_api(requests_mock, state):
    requests_mock.post(
        f"{API_URL}{RELEASE_PATH}",
        json={"state": state, "decremented": False},
        headers=JSON,
    )


def test_postrun_releases_the_instance_through_the_api(poweroff, requests_mock):
    _release_api(requests_mock, "terminated")

    _postrun()

    (request,) = requests_for(requests_mock, "POST", RELEASE_PATH)
    assert request.headers["Authorization"] == "Token TOKEN"
    assert request.headers["Host"] == "readthedocs.org"
    assert poweroff == []


def test_postrun_leaves_a_kept_instance_alone(poweroff, requests_mock):
    _release_api(requests_mock, "kept")

    _postrun()

    assert poweroff == []


def test_postrun_powers_off_when_the_release_fails(poweroff, requests_mock):
    _release_api(requests_mock, "failed")

    _postrun()

    assert poweroff == ["poweroff"]


def test_postrun_powers_off_when_the_api_is_unreachable(poweroff, requests_mock):
    requests_mock.post(f"{API_URL}{RELEASE_PATH}", status_code=503)

    _postrun()

    assert poweroff == ["poweroff"]


def test_postrun_powers_off_on_a_malformed_task(poweroff, requests_mock):
    """No kwargs to build an API client from: still never leak the instance."""
    sender = types.SimpleNamespace(name=constants.RUN_BUILD_TASK_NAME)

    tasks._on_run_build_postrun(sender, kwargs={})

    assert poweroff == ["poweroff"]


def test_postrun_keeps_a_debugging_instance_when_the_release_fails(poweroff, requests_mock):
    _release_api(requests_mock, "failed")

    _postrun(no_self_terminate=True)

    assert poweroff == []


def test_postrun_ignores_other_tasks(poweroff, requests_mock):
    """Only run_build owns the instance; nothing else may touch it."""
    _postrun(sender_name="some.other.task")

    assert requests_for(requests_mock, "POST", RELEASE_PATH) == []
    assert poweroff == []


# ---------------------------------------------------------------------------
# Uploaded builds (direct artifact upload)
#
# The user uploaded a ZIP of already-built docs, so there is no repository to
# reach: the worker must not sync versions. It still resolves resources.
# ---------------------------------------------------------------------------


@pytest.fixture
def prepare_uploaded_build(monkeypatch, api_client, mock_api):
    """Run ``_prepare_build`` for an uploaded build, spying on the version sync."""
    calls = {"sync_versions": 0}

    def _prepare(project=None):
        mock_api(project=project, build={"is_uploaded": True})

        def fake_sync(**kwargs):
            calls["sync_versions"] += 1

        monkeypatch.setattr(tasks, "_sync_versions", fake_sync)

        build, version = tasks._fetch_build(api_client, 42)
        result = tasks._prepare_build(api_client=api_client, build=build, version=version)
        return result, calls

    return _prepare




def test_prepare_build_skips_syncing_versions_for_uploaded_builds(prepare_uploaded_build):
    # There is no remote to ``git ls-remote``.
    _, calls = prepare_uploaded_build()

    assert calls["sync_versions"] == 0







def test_prepare_build_resolves_the_project_resources_for_uploaded_builds(
    prepare_uploaded_build,
):
    (memory, time_limit), _ = prepare_uploaded_build(
        project={"container_mem_limit": "2g", "container_time_limit": 600}
    )

    assert memory == "2g"
    assert time_limit == 600


def test_prepare_build_falls_back_to_default_resources_for_uploaded_builds(
    prepare_uploaded_build,
):
    (memory, time_limit), _ = prepare_uploaded_build()

    assert memory == constants.BUILD_MEMORY_LIMIT
    assert time_limit == constants.BUILD_TIME_LIMIT




def test_fetch_build_still_fails_uploaded_builds_without_a_version(api_client, requests_mock):
    requests_mock.get(
        f"{API_URL}/api/v2/build/42/", json={"id": 42, "is_uploaded": True}, headers=JSON
    )

    with pytest.raises(PreContainerFailure) as excinfo:
        tasks._fetch_build(api_client, 42)

    assert excinfo.value.message_id == BuildAppError.GENERIC_WITH_BUILD_ID


# ---------------------------------------------------------------------------
# Wall-clock limit
# ---------------------------------------------------------------------------


def test_time_limit_arms_and_disarms_the_alarm(monkeypatch):
    alarms = []
    monkeypatch.setattr(tasks.signal, "alarm", lambda seconds: alarms.append(seconds))

    with tasks._time_limit(900):
        pass

    assert alarms == [900, 0]


def test_time_limit_disarms_even_when_the_build_raises(monkeypatch):
    """A failed build must not leave an alarm armed for whatever runs next."""
    alarms = []
    monkeypatch.setattr(tasks.signal, "alarm", lambda seconds: alarms.append(seconds))

    with pytest.raises(RuntimeError):
        with tasks._time_limit(900):
            raise RuntimeError("boom")

    assert alarms[-1] == 0


def test_no_time_limit_leaves_the_alarm_alone(monkeypatch):
    alarms = []
    monkeypatch.setattr(tasks.signal, "alarm", lambda seconds: alarms.append(seconds))

    with tasks._time_limit(0):
        pass

    assert alarms == []


def test_time_limit_actually_fires():
    """
    Against the real signal machinery, not a stub.

    The runner installs a SIGALRM handler that raises ``BUILD_TIME_OUT``; this
    asserts the alarm we arm actually reaches a handler, rather than only that
    we called ``signal.alarm``.
    """
    fired = []

    def handler(signum, frame):
        fired.append(signum)
        raise TimeoutError

    previous = signal.signal(signal.SIGALRM, handler)
    try:
        with pytest.raises(TimeoutError):
            with tasks._time_limit(1):
                time.sleep(3)
    finally:
        signal.signal(signal.SIGALRM, previous)
        signal.alarm(0)

    assert fired == [signal.SIGALRM]


# ---------------------------------------------------------------------------
# Healthcheck
# ---------------------------------------------------------------------------


class FakeDockerClient:
    def __init__(self):
        self.execs = []

    def exec_create(self, **kwargs):
        self.execs.append(kwargs)
        return {"Id": "exec-id"}

    def exec_start(self, **kwargs):
        self.started = kwargs


def test_healthcheck_pings_the_build_from_the_container(monkeypatch):
    """
    Without these, ``Build.healthcheck`` stays NULL and
    ``finish_unhealthy_builds`` can never reap a build whose instance vanished.
    """
    monkeypatch.setattr(tasks.socket, "gethostname", lambda: "builder-i-abc123")
    client = FakeDockerClient()

    tasks._start_healthcheck(
        client,
        "build-42",
        {"RTD_HEALTHCHECK_API_HOST": "https://lb.example", "RTD_PRODUCTION_DOMAIN": "rtd.org"},
        42,
    )

    command = client.execs[0]["cmd"]
    assert client.execs[0]["container"] == "build-42"
    assert "https://lb.example/api/v2/build/42/healthcheck/?builder=builder-i-abc123" in command
    assert 'Host: rtd.org' in command
    assert f"sleep {constants.BUILD_HEALTHCHECK_DELAY}" in command


def test_healthcheck_runs_detached(monkeypatch):
    """It never returns, so a foreground exec would block the whole build."""
    client = FakeDockerClient()

    tasks._start_healthcheck(client, "build-42", {"RTD_HEALTHCHECK_API_HOST": "https://lb"}, 42)

    assert client.started["detach"] is True


def test_healthcheck_survives_the_load_balancers_certificate(monkeypatch):
    """
    The URL is the internal LB's raw AWS DNS name; its cert is for the
    production domain and it routes on ``Host``.
    """
    client = FakeDockerClient()

    tasks._start_healthcheck(client, "build-42", {"RTD_HEALTHCHECK_API_HOST": "https://lb"}, 42)

    assert "--insecure" in client.execs[0]["cmd"]


def test_no_healthcheck_host_is_a_no_op():
    client = FakeDockerClient()

    tasks._start_healthcheck(client, "build-42", {}, 42)

    assert client.execs == []


# Log context (#60): every line of a build carries its project and version.


@pytest.fixture
def log_context():
    """Start and end each test with an empty structlog context."""
    structlog.contextvars.clear_contextvars()
    yield
    structlog.contextvars.clear_contextvars()


def capture_logs_with_context():
    """Capture log entries with the bound context merged in, as in production."""
    return capture_logs(processors=[structlog.contextvars.merge_contextvars])


ENVIRONMENT = {"RTD_API_URL": API_URL, "RTD_PRODUCTION_DOMAIN": "readthedocs.org"}


def _run_build():
    tasks.run_build(build_pk=42, build_api_key="TOKEN", environment=ENVIRONMENT)


@pytest.fixture
def bootstrap_fails_with(monkeypatch, mock_api, fail_build_api):
    """Drive ``run_build`` until ``_prepare_build`` raises the given exception."""

    def _setup(exc):
        mock_api(project={"slug": "pip"}, version={"slug": "latest", "type": "branch"})
        monkeypatch.setattr(tasks.instance, "protect", lambda *args: None)

        def prepare(**kwargs):
            raise exc

        monkeypatch.setattr(tasks, "_prepare_build", prepare)

    return _setup


def test_fetch_build_binds_the_project_and_version_to_the_log_context(
    log_context, api_client, mock_api
):
    mock_api(project={"slug": "pip"}, version={"slug": "latest", "type": "branch"})

    tasks._fetch_build(api_client, 42)

    assert structlog.contextvars.get_contextvars() == {
        "version_id": 10,
        "project_id": 1,
        "project_slug": "pip",
        "version_slug": "latest",
        "version_type": "branch",
    }


def test_fetch_build_binds_the_version_before_failing_on_a_missing_project(
    log_context, api_client, mock_api
):
    mock_api(version={"project": None})

    with pytest.raises(PreContainerFailure):
        tasks._fetch_build(api_client, 42)

    context = structlog.contextvars.get_contextvars()
    assert context["version_id"] == 10
    # Missing values aren't bound as ``None``.
    assert "project_id" not in context
    assert "project_slug" not in context


def test_bootstrap_failure_logs_carry_the_project_and_version(log_context, bootstrap_fails_with):
    bootstrap_fails_with(PreContainerFailure(BuildUserError.GENERIC))

    with capture_logs_with_context() as logs:
        _run_build()

    failure = next(entry for entry in logs if entry["event"] == "Failing build at bootstrap.")
    assert failure["build_id"] == 42
    assert failure["project_slug"] == "pip"
    assert failure["version_slug"] == "latest"


def test_bootstrap_cancellation_logs_carry_the_project_and_version(
    log_context, bootstrap_fails_with
):
    bootstrap_fails_with(BuildCancelled(BuildCancelled.CANCELLED_BY_USER))

    with capture_logs_with_context() as logs:
        _run_build()

    cancelled = next(entry for entry in logs if entry["event"] == "Build cancelled.")
    assert cancelled["build_id"] == 42
    assert cancelled["project_slug"] == "pip"
    assert cancelled["version_slug"] == "latest"


def test_run_build_drops_the_context_of_a_previous_task(log_context, bootstrap_fails_with):
    """A recycled process must not tag this build's lines with another build's."""
    structlog.contextvars.bind_contextvars(build_id=1, project_slug="stale", build_os="stale")
    bootstrap_fails_with(PreContainerFailure(BuildUserError.GENERIC))

    with capture_logs_with_context() as logs:
        _run_build()

    received = next(entry for entry in logs if entry["event"] == "Received run_build task.")
    assert received["build_id"] == 42
    assert "project_slug" not in received
    assert "build_os" not in received
    assert structlog.contextvars.get_contextvars()["project_slug"] == "pip"
    assert "build_os" not in structlog.contextvars.get_contextvars()


def test_run_build_keeps_its_context_for_postrun(
    log_context, bootstrap_fails_with, poweroff, requests_mock
):
    """``task_postrun`` logs the release with the build's context still bound."""
    bootstrap_fails_with(PreContainerFailure(BuildUserError.GENERIC))
    _run_build()
    _release_api(requests_mock, "failed")

    with capture_logs_with_context() as logs:
        _postrun(no_self_terminate=True)

    (kept,) = [entry for entry in logs if entry["event"].startswith("Instance release failed")]
    assert kept["build_id"] == 42
    assert kept["project_slug"] == "pip"


def test_task_received_logs_the_build_id(log_context, consumer):
    request = types.SimpleNamespace(name=constants.RUN_BUILD_TASK_NAME, kwargs={"build_pk": 42})

    with capture_logs() as logs:
        tasks._on_run_build_received(consumer, request=request)

    assert logs[0]["build_id"] == 42
    # Logged, not bound: the main process outlives this build.
    assert structlog.contextvars.get_contextvars() == {}


@pytest.mark.parametrize("kwargs", [None, {}])
def test_task_received_still_cancels_without_task_kwargs(log_context, consumer, kwargs):
    request = types.SimpleNamespace(name=constants.RUN_BUILD_TASK_NAME, kwargs=kwargs)

    with capture_logs() as logs:
        tasks._on_run_build_received(consumer, request=request)

    assert logs[0]["build_id"] is None
    assert consumer.cancelled == [constants.RUN_BUILD_TASK_QUEUE]
