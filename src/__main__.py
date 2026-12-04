import hashlib
import json
import os
import sys
import tempfile
import time
from dataclasses import dataclass
from pprint import pprint
from shlex import join

from src import (
    DockerCommandError,
    get_deployed_images,
    get_error_log_count,
    get_image_identity,
    get_service_images,
    is_latest_reference,
    pull_images,
    send_to_discord,
    split_image_reference,
    up_containers,
)

PENDING_RESTARTS_DIR = os.path.join(
    os.path.abspath(os.path.dirname(os.path.dirname(__file__))), "pending_restarts"
)


def get_project_name(cwd: str):
    """Return the directory name of the project, ignoring any trailing slash."""
    return os.path.basename(os.path.abspath(cwd))


def is_restartable_project(cwd: str):
    """Return True if the project directory name is listed in restartable_projects.json."""
    path = os.path.join(
        os.path.abspath(os.path.dirname(os.path.dirname(__file__))),
        "restartable_projects.json",
    )
    if not os.path.exists(path):
        return False
    with open(path) as f:
        projects = json.load(f)
    return get_project_name(cwd) in projects


def pending_restart_path(cwd: str):
    """Return the marker file path of a project, keyed by its absolute path."""
    key = hashlib.sha256(os.path.abspath(cwd).encode("utf-8")).hexdigest()[:16]
    return os.path.join(PENDING_RESTARTS_DIR, f"{key}.json")


def write_pending_restart(cwd: str, services: list[str]):
    """Record the services whose automatic restart is about to run.

    The file is replaced atomically. Raises OSError when it cannot be written.
    """
    os.makedirs(PENDING_RESTARTS_DIR, exist_ok=True)
    fd, temp_path = tempfile.mkstemp(dir=PENDING_RESTARTS_DIR, suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump({"project": os.path.abspath(cwd), "services": services}, f)
        os.replace(temp_path, pending_restart_path(cwd))
    except BaseException:
        if os.path.exists(temp_path):
            os.remove(temp_path)
        raise


def read_pending_restart(cwd: str):
    """Return the services of a pending restart, or None when there is no marker.

    Raises ValueError, naming the file and the reason, when the marker is unreadable or invalid.
    """
    path = pending_restart_path(cwd)

    def invalid(reason: str):
        return ValueError(f"Invalid pending restart file {path}: {reason}")

    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except FileNotFoundError:
        return None
    except ValueError:
        raise invalid("not valid JSON") from None
    except OSError as e:
        raise invalid(f"cannot be read: {e}") from None

    if not isinstance(data, dict):
        raise invalid("not a JSON object")
    services = data.get("services")
    if (
        not isinstance(services, list)
        or not services
        or not all(isinstance(service, str) for service in services)
    ):
        raise invalid("services must be a non-empty list of strings")
    return services


def clear_pending_restart(cwd: str):
    """Remove the marker of a project; a missing file is not an error."""
    try:
        os.remove(pending_restart_path(cwd))
    except FileNotFoundError:
        pass


def format_identity(identity: tuple[str, str]):
    """Return "<version> (<12 hex chars of the image ID>)" for an (image_id, version) pair."""
    image_id, version = identity
    return f"{version} ({image_id.removeprefix('sha256:')[:12]})"


def get_deployed_identity(image_id: str):
    """Return (image_id, version) of a container's image, or (image_id, "unknown") if the image is gone locally.

    The container's image ID is enough to compare with the pulled tag, so a missing image must not abort the run.
    """
    try:
        return get_image_identity(image_id)
    except DockerCommandError as e:
        print(f"[WARN] Deployed image {image_id} is not available locally: {e}")
        return image_id, "unknown"


@dataclass
class ImageUpdates:
    versions: dict[str, dict[str, str]]
    services: list[str]


def update_images(cwd: str):
    """Return changed image versions and service names after pulling eligible services.

    Returns None when there are no eligible deployed images.
    Raises DockerCommandError when discovery, pulling, or target image inspection fails.
    """
    try:
        deployed = get_deployed_images(cwd)
        configured = get_service_images(cwd)
    except Exception as e:
        raise DockerCommandError("Failed to get docker compose images") from e

    deployed = [
        (service, configured[service], image_id)
        for service, _, image_id in deployed
        if service in configured and is_latest_reference(configured[service])
    ]
    if not deployed:
        print("No latest tag image found")
        return None

    prev_identities = [get_deployed_identity(image_id) for _, _, image_id in deployed]
    pprint(prev_identities)

    update_result = pull_images(
        cwd, list(dict.fromkeys(service for service, _, _ in deployed))
    )
    if not update_result:
        raise DockerCommandError("Failed to update images")

    identities = [get_image_identity(ref) for _, ref, _ in deployed]
    pprint(identities)

    update_versions = {}
    updated_services = []
    for (service, ref, _), prev, current in zip(deployed, prev_identities, identities):
        if prev[0] == current[0]:
            continue
        if service not in updated_services:
            updated_services.append(service)
        update_versions.setdefault(
            split_image_reference(ref)[0],
            {"prev": format_identity(prev), "current": format_identity(current)},
        )

    return ImageUpdates(update_versions, updated_services)


def clear_pending_restart_or_warn(cwd: str):
    try:
        clear_pending_restart(cwd)
    except OSError as e:
        print(
            f"[WARN] Failed to remove pending restart file {pending_restart_path(cwd)}: {e}"
        )


def retry_pending_restart(cwd: str):
    """Retry the restart recorded by an earlier failed run.

    Returns False when the run must stop with a failure.
    """
    try:
        services = read_pending_restart(cwd)
    except ValueError as e:
        print(f"[ERROR] {e}")
        return False
    if services is None:
        return True

    print(f"[INFO] Retrying pending restart for services: {', '.join(services)}")
    if not up_containers(cwd, services):
        notify(
            cwd,
            "FAILED (UP)",
            0,
            services,
            {},
            "Pending restart retried but FAILED (%s)",
        )
        return False
    clear_pending_restart_or_warn(cwd)
    time.sleep(10)
    notify(
        cwd,
        "SUCCESS",
        get_error_log_count(cwd),
        services,
        {},
        "Pending restart retried and succeeded (%s)",
    )
    return True


def notify(
    cwd: str,
    restart_status: str,
    error_log_count: int,
    services: list[str],
    versions: dict[str, dict[str, str]],
    title: str | None = None,
):
    """Post the result to the Discord webhook, if one is configured."""
    discord_webhook_url = os.getenv("CIU_DISCORD_WEBHOOK_URL")
    if discord_webhook_url is None:
        print("[INFO] Discord webhook url id not found")
        return

    status_key = "FAILED" if restart_status.startswith("FAILED") else restart_status

    title = (
        title
        or {
            "SUCCESS": "Docker image updated and restarted (%s)",
            "FAILED": "Docker image updated but FAILED to restart (%s)",
            "NOT-RESTARTABLE": "Docker image updated (%s)",
        }[status_key]
    )
    apply_command = join(
        ["docker", "compose", "up", "--no-deps", "--pull", "never", "-d", *services]
    )
    description = {
        "SUCCESS": ""
        if error_log_count == 0
        else f"But after restarted found error: {error_log_count}\n",
        "FAILED": "Please check the project manually",
        "NOT-RESTARTABLE": f"Please apply the update with `{apply_command}`.\n",
    }[status_key]
    color = {
        "SUCCESS": 0x00FF00 if error_log_count == 0 else 0xFFA500,  # green or orange
        "FAILED": 0xFF0000,  # red
        "NOT-RESTARTABLE": 0xFFFF00,  # yellow
    }[status_key]

    send_to_discord(
        discord_webhook_url,
        "",
        {
            "title": title % get_project_name(cwd),
            "description": f"{description}Target directory: {cwd}",
            "fields": [
                {
                    "name": image_name,
                    "value": f"prev: {image['prev']}\ncurrent: {image['current']}",
                    "inline": True,
                }
                for image_name, image in versions.items()
            ],
            "footer": {
                "text": f"Hostname: {os.uname()[1]}",
            },
            "color": color,
        },
    )


def main():
    if len(sys.argv) > 1:
        cwd = sys.argv[1]
    else:
        cwd = os.getcwd()

    if (
        os.path.exists(pending_restart_path(cwd))
        and is_restartable_project(cwd)
        and not retry_pending_restart(cwd)
    ):
        return 1

    try:
        res = update_images(cwd)
    except (DockerCommandError, OSError) as e:
        print(f"[ERROR] {e}")
        return 1
    if res is None:
        print("[INFO] Target image not found")
        return 0

    if not res.versions:
        print("[INFO] Update not found")
        return 0

    restart_status = "NOT-RESTARTABLE"
    error_log_count = 0
    if is_restartable_project(cwd):
        print("[INFO] Applying updates to eligible services")
        try:
            write_pending_restart(cwd, res.services)
        except OSError as e:
            print(
                f"[WARN] Failed to record pending restart in {pending_restart_path(cwd)}: {e}; "
                "a failed restart will not be retried"
            )
        if up_containers(cwd, res.services):
            clear_pending_restart_or_warn(cwd)
            restart_status = "SUCCESS"
            # give the containers time to start before scanning their logs
            time.sleep(10)
            error_log_count = get_error_log_count(cwd)
        else:
            restart_status = "FAILED (UP)"

    exit_status = 1 if restart_status.startswith("FAILED") else 0

    notify(cwd, restart_status, error_log_count, res.services, res.versions)

    return exit_status


if __name__ == "__main__":
    sys.exit(main())
