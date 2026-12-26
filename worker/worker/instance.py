"""
EC2 instance lifecycle, delegated to the Read the Docs API.

The instance holds no AWS credentials. ``protect`` and ``release`` hit the
``instance/*`` build endpoints and the web tier makes the Auto Scaling calls,
or skips them in development: the worker always calls the API so dev matches
production. ``poweroff`` is the fallback when the API can't be reached: the
launch template terminates the instance on shutdown.
"""

import json
import os
import subprocess
from enum import StrEnum
from pathlib import Path

import structlog


log = structlog.get_logger(__name__)


class InstanceState(StrEnum):
    """Outcome of an instance release, as the API reports it."""

    TERMINATED = "terminated"
    KEPT = "kept"
    FAILED = "failed"


POWEROFF_COMMAND = ["sudo", "--non-interactive", "/usr/bin/systemctl", "poweroff"]
POWEROFF_TIMEOUT_SECONDS = 30

INSTANCE_DATA_PATH = Path("/run/cloud-init/instance-data.json")
PRODUCT_NAME_PATH = Path("/sys/devices/virtual/dmi/id/product_name")


def _is_docker_compose() -> bool:
    return bool(os.environ.get("RTD_DOCKER_COMPOSE"))


def protect(api_client, build_pk: int, hostname: str) -> bool:
    """Claim ``build_pk`` for this instance and protect it from ASG scale-in."""
    try:
        api_client.build(build_pk).instance.protect.post({"builder": hostname})
    except Exception:
        # Never fail a build over this; the ASG may still scale the instance in.
        log.exception("Failed to protect the instance.", builder=hostname)
        return False

    log.info("Instance protected from scale-in.", builder=hostname)
    return True


def release(api_client, build_pk: int, hostname: str) -> InstanceState:
    """
    Ask the API to release and terminate this instance.

    ``hostname`` names the instance to terminate: a build delivered to two
    instances is claimed by only one, so the API can't tell from the build
    which one is asking.

    Only ``FAILED`` (or an unreachable API) should make the caller power off
    the host.
    """
    try:
        response = api_client.build(build_pk).instance.release.post({"builder": hostname}) or {}
    except Exception:
        log.exception("Failed to release the instance.")
        return InstanceState.FAILED

    try:
        state = InstanceState(response.get("state"))
    except ValueError:
        log.error("Unexpected instance release response.", response=response)
        return InstanceState.FAILED

    log.info("Instance released.", state=state, decremented=response.get("decremented"))
    return state


def poweroff():
    """Shut the host down. The launch template terminates it on shutdown."""
    if _is_docker_compose():
        log.warning("Refusing to power off under docker-compose.")
        return

    log.warning("Powering off the instance.")
    try:
        subprocess.run(POWEROFF_COMMAND, check=True, timeout=POWEROFF_TIMEOUT_SECONDS)
    except Exception:
        log.exception("Power off failed; the instance needs manual cleanup.")


def metadata() -> dict:
    """
    Instance type and lifecycle (``spot`` or ``on-demand``) of this host.

    Bound to the build's logs: behavior differs between instance types and
    spot instances can be reclaimed, and neither is visible in the logs otherwise.
    Read from what cloud-init saved at boot, falling back to the hardware
    information for the instance type. Missing values are left out.
    """
    try:
        data = json.loads(INSTANCE_DATA_PATH.read_text())["ds"]["meta_data"]
    except Exception:
        data = {}

    instance_type = data.get("instance-type")
    if not instance_type:
        try:
            instance_type = PRODUCT_NAME_PATH.read_text().strip()
        except OSError:
            instance_type = None

    found = {
        "instance_type": instance_type,
        "instance_lifecycle": data.get("instance-life-cycle"),
    }
    return {key: value for key, value in found.items() if value}
