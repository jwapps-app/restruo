"""Which manager a container belongs to.

Several managers can watch one Docker host — Portainer, Arcane and Komodo all
read the same socket — but only one of them deployed any given compose
project, and only that one may redeploy or change it. Two managers acting on
one stack is how a stack ends up half one configuration and half another.

Compose records where a project was deployed from in a label on every
container it creates, and each manager keeps its projects in a directory of
its own. So the directory says who the owner is:

    /data/compose/12                      Portainer
    /app/data/projects/whoami             Arcane (its default)
    /etc/komodo/stacks/whoami             Komodo
    /home/me/stacks/thing                 nobody's: compose run by hand
    (no compose labels at all)            a container on its own

Those directories can be moved in every one of these tools, so the mapping
is configuration (config.ownership), and an Arcane instance adds the roots
it reports for itself.

One more kind of owner is not a manager at all: an application that creates
and runs its own containers, as Nextcloud AIO does (managed.py). No manager
deployed those, so by the table above they are nobody's — and yet they are
the last thing to be recreated from outside. They are the application's,
and are changed nowhere but in it.
"""

PORTAINER = "portainer"
ARCANE = "arcane"
KOMODO = "komodo"
CLI = "cli"                  # a compose project nobody's manager deployed
STANDALONE = "standalone"    # not part of a compose project at all
APP = "app"                  # an application that manages its own containers

# Owners that are managers: something else that deploys, and so something
# whose stacks nobody else may touch.
MANAGERS = (PORTAINER, ARCANE, KOMODO)

LABELS = {
    PORTAINER: "Portainer",
    ARCANE: "Arcane",
    KOMODO: "Komodo",
    CLI: "compose, by hand",
    STANDALONE: "standalone",
}

WORKING_DIR_LABEL = "com.docker.compose.project.working_dir"
PROJECT_LABEL = "com.docker.compose.project"
SWARM_STACK_LABEL = "com.docker.stack.namespace"

DEFAULT_PATHS = {
    PORTAINER: ["/data/compose"],
    ARCANE: ["/app/data/projects"],
    KOMODO: ["/etc/komodo/stacks"],
}


def _clean(path: str) -> str:
    path = (path or "").strip()
    return path.rstrip("/") if len(path) > 1 else path


def _under(path: str, root: str) -> bool:
    """`path` is `root` or inside it — by path segment, so /data/compose2 is
    not under /data/compose."""
    return bool(root) and (path == root or path.startswith(root + "/"))


class Ownership:
    def __init__(self, paths: dict[str, list[str]] | None = None, apps=None):
        if apps is None:
            # What is built in holds wherever ownership is asked about.
            from .managed import ManagedApps
            apps = ManagedApps()
        self.apps = apps
        self._paths: dict[str, set[str]] = {}
        for owner, roots in (paths if paths is not None else DEFAULT_PATHS).items():
            for root in roots:
                self.learn(owner, root)

    def learn(self, owner: str, root: str) -> None:
        """Add a directory `owner` keeps its projects in — from configuration,
        or reported by the manager itself."""
        root = _clean(root)
        # "/" would claim every compose project on the host.
        if owner in MANAGERS and root.startswith("/") and root != "/":
            self._paths.setdefault(owner, set()).add(root)

    def paths(self) -> dict[str, list[str]]:
        return {owner: sorted(roots) for owner, roots in self._paths.items()}

    def owner_of_path(self, working_dir: str) -> str:
        """The owner of a compose project deployed from this directory. The
        longest matching root wins, so a manager whose directory sits inside
        another's is still told apart."""
        path = _clean(working_dir)
        best, best_length = CLI, -1
        for owner, roots in self._paths.items():
            for root in roots:
                if _under(path, root) and len(root) > best_length:
                    best, best_length = owner, len(root)
        return best

    def owner_of(self, labels: dict | None) -> str:
        """The owner of a container, from its labels."""
        labels = labels or {}
        working_dir = labels.get(WORKING_DIR_LABEL)
        if working_dir:
            return self.owner_of_path(working_dir)
        if labels.get(PROJECT_LABEL) or labels.get(SWARM_STACK_LABEL):
            # Part of a project, deployed by something that left no address.
            return CLI
        return STANDALONE

    def app_of(self, labels: dict | None, name: str | None):
        """The application that manages this container for itself, if one
        does (a managed.ManagedApp). What a manager deployed is that
        manager's whatever it is called, so it is never one of these."""
        if self.owner_of(labels) in MANAGERS:
            return None
        return self.apps.match(labels, name)

    def why_not(self, labels: dict | None, name: str | None, through: str) -> str | None:
        """Why a container must not be changed through `through` — or None
        when it may be."""
        reason = may_act(self.owner_of(labels), through)
        if reason:
            return reason
        app = self.app_of(labels, name)
        return app.reason if app else None


def may_act(owner: str, through: str) -> str | None:
    """Why `through` (the kind of manager a request would go through) must
    not change something `owner` owns — or None when it may.

    A manager's stack is changed through that manager and no other. What no
    manager owns — a compose project run by hand, a bare container — is
    nobody's to protect, and stays actionable.
    """
    if owner in MANAGERS and owner != through:
        return (f"{LABELS[owner]} deployed this, so only {LABELS[owner]} may change it — "
                f"two managers acting on one stack is how it ends up in pieces.")
    return None
