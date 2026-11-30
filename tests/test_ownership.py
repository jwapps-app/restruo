"""Who deployed a container decides who may change it.

Each row of the table in app/ownership.py — which is each kind of thing found
on the homelab's test host — has a test here, along with the two ways the
mapping moves: configuration, and what a manager reports about itself.
"""
import pytest

from app.config import OwnershipConfig
from app.ownership import (
    ARCANE, CLI, KOMODO, PORTAINER, STANDALONE, Ownership, may_act,
)

WD = "com.docker.compose.project.working_dir"
PROJECT = "com.docker.compose.project"


@pytest.mark.parametrize("labels,owner", [
    ({PROJECT: "web", WD: "/data/compose/12"}, PORTAINER),
    ({PROJECT: "web", WD: "/data/compose/12/v3"}, PORTAINER),
    ({PROJECT: "whoami", WD: "/app/data/projects/whoami"}, ARCANE),
    ({PROJECT: "whoami-komodo", WD: "/etc/komodo/stacks/whoami-komodo"}, KOMODO),
    ({PROJECT: "arcane-agent", WD: "/home/me/stacks/arcane-agent"}, CLI),
    ({PROJECT: "komodo", WD: "/home/me/docker/komodo"}, CLI),
    ({}, STANDALONE),                                   # portainer_agent: docker run
    (None, STANDALONE),
    ({"maintainer": "x"}, STANDALONE),
    ({PROJECT: "old"}, CLI),                            # compose, but it left no address
    ({"com.docker.stack.namespace": "swarm"}, CLI),
])
def test_every_kind_of_container_is_told_apart(labels, owner):
    assert Ownership().owner_of(labels) == owner


def test_a_directory_that_merely_starts_the_same_is_not_inside():
    owners = Ownership()
    assert owners.owner_of_path("/data/compose2/7") == CLI
    assert owners.owner_of_path("/data/compose") == PORTAINER
    assert owners.owner_of_path("/data/compose/") == PORTAINER


def test_arcane_in_its_own_directory_needs_telling():
    """This homelab keeps Arcane's projects under a home directory, which
    out of the box reads as compose run by hand."""
    path = "/home/me/arcane/projects/whoami-arcane"
    assert Ownership().owner_of_path(path) == CLI
    told = Ownership()
    told.learn(ARCANE, "/home/me/arcane/projects/")
    assert told.owner_of_path(path) == ARCANE
    assert told.owner_of_path("/home/me/arcane/other") == CLI
    assert told.owner_of_path("/app/data/projects/x") == ARCANE, "the default still holds"


def test_the_more_specific_directory_wins():
    owners = Ownership({PORTAINER: ["/srv"], KOMODO: ["/srv/komodo/stacks"]})
    assert owners.owner_of_path("/srv/komodo/stacks/a") == KOMODO
    assert owners.owner_of_path("/srv/other") == PORTAINER


@pytest.mark.parametrize("owner,root", [(ARCANE, "/"), (ARCANE, ""), (ARCANE, "relative/path"),
                                        ("someone", "/opt/x"), (CLI, "/home")])
def test_nothing_can_claim_the_whole_host_or_be_a_made_up_manager(owner, root):
    owners = Ownership({})
    owners.learn(owner, root)
    assert owners.paths() == {}


def test_paths_come_from_the_environment(monkeypatch):
    monkeypatch.setenv("RESTRUO_OWNER_PATHS",
                       " arcane=/home/me/arcane/projects , komodo=/opt/komodo/stacks,arcane=/srv/a ")
    assert OwnershipConfig().paths == {"arcane": ["/home/me/arcane/projects", "/srv/a"],
                                       "komodo": ["/opt/komodo/stacks"]}
    monkeypatch.setenv("RESTRUO_OWNER_PATHS", "")
    assert OwnershipConfig().paths == {}


@pytest.mark.parametrize("value", ["docker=/x", "arcane=relative", "arcane=/"])
def test_a_mistyped_owner_path_is_refused_with_a_reason(monkeypatch, value):
    monkeypatch.setenv("RESTRUO_OWNER_PATHS", value)
    with pytest.raises(ValueError, match="RESTRUO_OWNER_PATHS"):
        OwnershipConfig()


@pytest.mark.parametrize("owner,through,allowed", [
    (PORTAINER, PORTAINER, True),
    (ARCANE, PORTAINER, False),       # Arcane's stack, seen through Portainer
    (KOMODO, PORTAINER, False),
    (PORTAINER, ARCANE, False),       # and the reverse
    (ARCANE, ARCANE, True),
    (CLI, PORTAINER, True),           # nobody's manager owns it
    (STANDALONE, PORTAINER, True),
])
def test_a_managers_stack_is_changed_through_that_manager_only(owner, through, allowed):
    reason = may_act(owner, through)
    assert (reason is None) is allowed
    if reason:
        assert "only" in reason
