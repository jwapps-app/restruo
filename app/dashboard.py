"""The rows the dashboard shows, built from an Inventory.

Everything the page needs to decide how a row looks and what its buttons do
is computed here and sent as a field: whether it can be stopped, whether it
needs the helper, whether it is stopped, whether it is Restruo itself. The
page renders those; it never matches on image names or state words.

These are a Portainer's rows. Another kind of manager (app/arcane.py) sends
rows of the same shape, and consolidate.py adds to every row, whoever sent
it, who owns it and whether it may be acted on from where it is shown.
"""

import logging

from . import health
from .errors import describe
from .inventory import Inventory, StackEntry, read_inventory
from .ownership import PORTAINER
from .portainer import (
    STACK_INACTIVE,
    PortainerClient,
    cannot_recreate_image,
    container_is_down,
    container_name,
    external_volumes,
    extract_images,
    helper_kind,
    interpolate,
    is_restruo_image,
    is_self_critical_image,
    normalize_container,
    normalize_stack,
    stack_env,
    stack_member,
)

logger = logging.getLogger("restruo.dashboard")


def stack_row(entry: StackEntry, inventory: Inventory) -> dict:
    stack = entry.stack
    endpoint_id = stack["EndpointId"]
    # What its containers really run, and what its file says it uses.
    images = [inventory.ref(endpoint_id, c) for c in entry.containers] + entry.images
    row = normalize_stack(stack, entry.images)
    row["containersTotal"] = len(entry.containers)
    row["downNames"] = [container_name(c) for c in entry.containers if container_is_down(c)]
    row["members"] = [stack_member(c) for c in entry.containers]
    # Unknown is not the same as fine.
    row["unchecked"] = endpoint_id not in inventory.containers
    row["environment"] = inventory.environments.get(endpoint_id, "")
    row["stopped"] = stack.get("Status") == STACK_INACTIVE
    row["running"] = not row["stopped"]
    # Stacks running Portainer or Restruo can't be stopped from here…
    row["selfCritical"] = any(is_self_critical_image(i) for i in images)
    # …and one running Portainer or an agent can't be redeployed from here.
    row["updateProtected"] = any(cannot_recreate_image(i) for i in images)
    # Updating this one restarts the dashboard itself.
    row["isSelf"] = any(is_restruo_image(i) for i in images)
    # For consolidate.py: Portainer lists a stack because it deployed it.
    row["_owner"] = PORTAINER
    row["_host"] = inventory.hosts.get(endpoint_id, "")
    row["_members"] = [c.get("Id") for c in entry.containers]
    row["_claims"] = stack_claims(entry)
    return row


def stack_claims(entry: StackEntry) -> dict:
    """For cleanup.py: what this stack needs kept while it has no containers
    to hold on to it — the images its file names and the volumes it uses
    without having made them. `complete` is whether that could be read: a
    stack with containers needs nothing said, since they hold what it uses."""
    env = stack_env(entry.stack)
    return {
        # An image whose variables cannot be resolved is passed on as
        # written; the repository may still be legible.
        "images": [interpolate(image, env) or image for image in extract_images(entry.file)],
        "volumes": external_volumes(entry.file, env),
        "complete": bool(entry.file.strip()) or bool(entry.containers),
    }


def container_row(endpoint_id: int, container: dict, inventory: Inventory) -> dict:
    image = inventory.ref(endpoint_id, container)
    row = normalize_container(container, endpoint_id)
    row["image"] = image
    row["environment"] = inventory.environments.get(endpoint_id, "")
    row["stopped"] = health.is_stopped(container)
    row["running"] = (container.get("State") or "").lower() == "running"
    # "agent", "portainer" or "": replaced by the helper rather than recreated.
    row["helper"] = helper_kind(image)
    row["selfCritical"] = is_self_critical_image(image)
    row["isSelf"] = is_restruo_image(image)
    # For consolidate.py: whose it is follows from where it was deployed from.
    row["_host"] = inventory.hosts.get(endpoint_id, "")
    row["_labels"] = container.get("Labels") or {}
    return row


def environment_errors(inventory: Inventory) -> dict[str, str]:
    """What could not be read, by environment name — reported as such, never
    as "nothing there"."""
    errors: dict[str, str] = {}
    if inventory.environments_error:
        errors["(all)"] = f"could not list environments: {inventory.environments_error}"
    for endpoint_id, reason in inventory.container_errors.items():
        errors[inventory.environment_name(endpoint_id)] = f"could not list containers: {reason}"
    return errors


async def instance_view(iid: int, name: str, client: PortainerClient) -> dict:
    """One instance's section of the dashboard."""
    view = {
        "instance": {"id": iid, "name": name},
        "stacks": [],
        "containers": [],
        "reachable": True,
        "error": None,
    }
    try:
        inventory = await read_inventory(client)
    except Exception as exc:
        view.update(reachable=False, error=describe(exc))
        logger.warning("Instance %r unreachable: %s", name, describe(exc))
        # Whatever went wrong, start the next poll from a clean connection and
        # a fresh login — the same reset that re-saving the instance performs.
        await client.reconnect()
        return view
    # Environment names are kept so each row can say where it actually runs.
    view["environments"] = len(inventory.environments)
    view["environmentErrors"] = environment_errors(inventory)
    # For cleanup.py: which machine each environment is, and whether every
    # stack could be placed on one.
    view["_hosts"] = {str(endpoint_id): host for endpoint_id, host in inventory.hosts.items()}
    view["_unread"] = ["its environments"] if inventory.environments_error else []
    view["stacks"] = [stack_row(entry, inventory) for entry in inventory.stacks]
    view["containers"] = [
        container_row(endpoint_id, container, inventory)
        for endpoint_id, container in inventory.standalone
    ]
    return view
