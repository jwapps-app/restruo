"""One row per container, however many managers can see it.

Portainer and Arcane read the same Docker socket, so a host configured in
both is reported twice over: every Portainer stack also turns up among
Arcane's containers, and every Arcane project among Portainer's. Shown
as-is that is a dashboard of duplicates, and worse, two sets of buttons for
one stack.

Each instance's section arrives here saying what it saw. This decides, for
every container, the one instance that shows it — its owner's, when its
owner is configured — tags each row with its owner, and marks the rows that
must not be acted on from where they are shown: another manager's, and
those an application manages for itself (managed.py), which are nobody's
to act on from here at all.

It works the same on dashboard sections and on update-check results; both
are a list of {"instance", "stacks", "containers"} whose rows carry

    _host      the machine's own name, the same whichever manager reports it
    _members   a stack's container ids
    _dir       the directory a stack was deployed from
    _labels    a container's compose labels
    _owner     an owner that needs no working out (a Portainer stack)

Those are internal and are stripped before anything is returned; a row
leaves with its `host` instead, since that name is what anything kept about
a container across managers is filed under (expected.py). The input is
never modified: a section can be shown again from memory.
"""

import copy

from .ownership import APP, LABELS, PORTAINER, Ownership, may_act

# Kinds of manager Restruo reads and does not act through, with why. None
# at present: this is where the next one starts out.
READ_ONLY_KINDS: dict[str, str] = {}


def _kind(section: dict) -> str:
    return (section.get("instance") or {}).get("kind") or PORTAINER


def _host(row: dict) -> str:
    return str(row.get("_host") or "").strip().lower()


def _rows(section: dict):
    """(row, is_stack, container ids it stands for) for every row."""
    for row in section.get("stacks") or []:
        yield row, True, list(row.get("_members") or [])
    for row in section.get("containers") or []:
        yield row, False, [row.get("id")]


def consolidate(sections: list[dict], ownership: Ownership) -> list[dict]:
    sections = copy.deepcopy(sections)

    # What a manager reports about itself comes first: where Arcane keeps its
    # projects decides who owns a container Portainer is showing.
    for section in sections:
        for root in section.pop("_roots", None) or []:
            ownership.learn(_kind(section), root)

    for section in sections:
        for row, is_stack, _ in _rows(section):
            if row.get("_owner"):
                row["owner"] = row["_owner"]
            elif is_stack:
                row["owner"] = ownership.owner_of_path(row.get("_dir") or "")
            else:
                row["owner"] = ownership.owner_of(row.get("_labels"))
                # An application that runs its own containers (managed.py).
                app = ownership.app_of(row.get("_labels"), row.get("name"))
                if app is not None:
                    row["owner"], row["_app"] = APP, app

    # Who shows each container. Best first: the instance that lists it as one
    # of its own stacks and is its owner's kind; then any instance of its
    # owner's kind; then whichever instance comes first on the dashboard.
    claims: dict[tuple[str, str], tuple[int, int]] = {}
    for index, section in enumerate(sections):
        if section.get("reachable") is False or section.get("error"):
            continue
        for row, is_stack, ids in _rows(section):
            host = _host(row)
            if not host:
                continue  # a machine that cannot be named is compared with nothing
            owned_here = row["owner"] == _kind(section)
            rank = 0 if (owned_here and is_stack) else 1 if owned_here else 2
            for cid in ids:
                if cid and (rank, index) < claims.get((host, cid), (9, 0)):
                    claims[(host, cid)] = (rank, index)

    for index, section in enumerate(sections):
        kind = _kind(section)
        for key in ("stacks", "containers"):
            if key not in section:
                continue
            kept = []
            for row, _, ids in _rows({key: section[key] or []}):
                host = _host(row)
                shown_by = [claims[(host, cid)][1] for cid in ids if (host, cid) in claims]
                # A stack with nothing on the host (stopped, never deployed)
                # has nobody to be compared with, and stays where it is.
                if shown_by and index not in shown_by:
                    continue
                app = row.get("_app")
                reason = READ_ONLY_KINDS.get(kind) or \
                    (app.reason if app else may_act(row["owner"], kind))
                row["ownerLabel"] = app.name if app else LABELS.get(row["owner"], row["owner"])
                row["host"] = str(row.get("_host") or "").strip()
                if app:
                    # Where it is changed instead, when that has been said.
                    row["managedBy"] = {"id": app.id, "name": app.name,
                                        "url": ownership.apps.url(app.id, row["host"])}
                row["readOnly"] = bool(reason)
                if reason:
                    row["readOnlyReason"] = reason
                kept.append({k: v for k, v in row.items() if not k.startswith("_")})
            section[key] = kept
        for key in [k for k in section if k.startswith("_")]:
            del section[key]
    return sections
