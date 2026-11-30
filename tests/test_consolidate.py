"""One row per container, however many managers can see it.

Portainer and Arcane read the same Docker socket. A host configured in both
is reported twice: every Portainer stack is also among Arcane's containers,
and every Arcane project among Portainer's. Each container is shown once —
under its owner — and marked when it must not be acted on from there.
"""
import copy

from app.consolidate import consolidate
from app.ownership import ARCANE, Ownership

WD = "com.docker.compose.project.working_dir"
ARCANE_ROOT = "/home/me/arcane/projects"


def section(iid, kind, *, stacks=(), containers=(), roots=(), **extra):
    return {"instance": {"id": iid, "name": f"{kind}-{iid}", "kind": kind},
            "stacks": list(stacks), "containers": list(containers), "reachable": True,
            "error": None, **({"_roots": list(roots)} if roots else {}), **extra}


def p_stack(sid, name, members, host="docker-sandbox"):
    return {"id": sid, "name": name, "_owner": "portainer", "_host": host, "_members": members}


def a_project(pid, name, members, path, host="docker-sandbox"):
    return {"id": pid, "name": name, "_host": host, "_members": members, "_dir": path}


def ctr(cid, name, working_dir=None, host="docker-sandbox"):
    labels = {"com.docker.compose.project": name, WD: working_dir} if working_dir else {}
    return {"id": cid, "name": name, "_host": host, "_labels": labels}


def sandbox():
    """docker-sandbox as both managers report it: a Portainer stack, an Arcane
    project, a Komodo stack, compose run by hand, and a bare container."""
    portainer = section(5, "portainer",
        stacks=[p_stack(1, "dozzle", ["c-dozzle"])],
        containers=[
            ctr("c-whoami-a", "whoami-arcane", f"{ARCANE_ROOT}/whoami-arcane"),
            ctr("c-whoami-k", "whoami-komodo", "/etc/komodo/stacks/whoami-komodo"),
            ctr("c-komodo", "komodo-core-1", "/home/me/docker/komodo"),
            ctr("c-agent", "portainer_agent"),
        ])
    arcane = section(9, "arcane", roots=[ARCANE_ROOT],
        stacks=[a_project("p-who", "whoami-arcane", ["c-whoami-a"], f"{ARCANE_ROOT}/whoami-arcane"),
                a_project("p-draft", "drafted", [], f"{ARCANE_ROOT}/drafted")],
        containers=[
            ctr("c-dozzle", "dozzle", "/data/compose/1"),
            ctr("c-whoami-k", "whoami-komodo", "/etc/komodo/stacks/whoami-komodo"),
            ctr("c-komodo", "komodo-core-1", "/home/me/docker/komodo"),
            ctr("c-agent", "portainer_agent"),
        ])
    return [portainer, arcane]


def shown(sections):
    return {s["instance"]["id"]: sorted(r["name"] for r in s["stacks"] + s["containers"])
            for s in sections}


def row(sections, iid, name):
    for s in sections:
        if s["instance"]["id"] == iid:
            return next(r for r in s["stacks"] + s["containers"] if r["name"] == name)


def test_every_container_is_shown_once_under_its_owner():
    out = consolidate(sandbox(), Ownership())
    assert shown(out) == {
        # Portainer keeps its own stack, and what no configured manager owns.
        5: ["dozzle", "komodo-core-1", "portainer_agent", "whoami-komodo"],
        # Arcane keeps its projects — the deployed one and the one that is only defined.
        9: ["drafted", "whoami-arcane"],
    }


def test_each_row_says_whose_it_is():
    out = consolidate(sandbox(), Ownership())
    owners = {name: (row(out, iid, name)["owner"], row(out, iid, name)["ownerLabel"])
              for iid, name in [(5, "dozzle"), (9, "whoami-arcane"), (5, "whoami-komodo"),
                                (5, "komodo-core-1"), (5, "portainer_agent")]}
    assert owners == {
        "dozzle": ("portainer", "Portainer"),
        "whoami-arcane": ("arcane", "Arcane"),
        "whoami-komodo": ("komodo", "Komodo"),
        "komodo-core-1": ("cli", "compose, by hand"),
        "portainer_agent": ("standalone", "standalone"),
    }


def test_only_the_owner_may_act_and_arcane_is_only_read():
    out = consolidate(sandbox(), Ownership())
    assert row(out, 5, "dozzle")["readOnly"] is False
    assert row(out, 5, "komodo-core-1")["readOnly"] is False, "nobody's manager owns it"
    assert row(out, 5, "portainer_agent")["readOnly"] is False
    komodo = row(out, 5, "whoami-komodo")
    assert komodo["readOnly"] is True and "only Komodo" in komodo["readOnlyReason"]
    assert all(r["readOnly"] for r in out[1]["stacks"]), "Restruo does not act through Arcane yet"
    assert "does not act through it yet" in row(out, 9, "whoami-arcane")["readOnlyReason"]


def test_arcanes_own_directory_is_learned_from_arcane():
    """Without it, a project under a home directory reads as compose run by
    hand, and Portainer would be offered buttons for Arcane's stack."""
    owners = Ownership()
    consolidate(sandbox(), owners)
    assert ARCANE_ROOT in owners.paths()[ARCANE]


def test_what_arcane_owns_is_not_actionable_through_portainer_when_arcane_is_not_configured():
    owners = Ownership()
    owners.learn(ARCANE, ARCANE_ROOT)
    out = consolidate(sandbox()[:1], owners)
    whoami = row(out, 5, "whoami-arcane")
    assert whoami["owner"] == "arcane" and whoami["readOnly"] is True


def test_order_decides_who_shows_what_nobody_owns():
    portainer, arcane = sandbox()
    out = consolidate([arcane, portainer], Ownership())
    assert shown(out) == {
        9: ["drafted", "komodo-core-1", "portainer_agent", "whoami-arcane", "whoami-komodo"],
        5: ["dozzle"],
    }


def test_the_same_container_id_on_two_machines_is_two_containers():
    """Hosts cloned from one template share container ids."""
    a = section(5, "portainer", containers=[ctr("3c8646c2b71b", "portainer_agent", host="docker-audio")])
    b = section(9, "arcane", containers=[ctr("3c8646c2b71b", "portainer_agent", host="docker-vault")])
    assert shown(consolidate([a, b], Ownership())) == {5: ["portainer_agent"], 9: ["portainer_agent"]}


def test_host_names_are_compared_without_case_and_an_unnamed_host_with_nothing():
    a = section(5, "portainer", containers=[ctr("c1", "x", host="Docker-Audio"), ctr("c2", "y", host="")])
    b = section(9, "arcane", containers=[ctr("c1", "x", host="docker-audio"), ctr("c2", "y", host="")])
    assert shown(consolidate([a, b], Ownership())) == {5: ["x", "y"], 9: ["y"]}


def test_an_unreachable_instance_claims_nothing():
    portainer, arcane = sandbox()
    portainer.update(reachable=False, error="ConnectTimeout", stacks=[], containers=[])
    out = consolidate([portainer, arcane], Ownership())
    assert shown(out)[9] == ["dozzle", "drafted", "komodo-core-1", "portainer_agent",
                             "whoami-arcane", "whoami-komodo"]
    assert row(out, 9, "dozzle")["owner"] == "portainer"


def test_two_portainers_on_one_host_each_keep_their_own_stacks():
    first = section(1, "portainer", stacks=[p_stack(1, "a", ["c-a"])],
                    containers=[ctr("c-b", "b", "/data/compose/7")])
    second = section(2, "portainer", stacks=[p_stack(7, "b", ["c-b"])],
                     containers=[ctr("c-a", "a", "/data/compose/1")])
    assert shown(consolidate([first, second], Ownership())) == {1: ["a"], 2: ["b"]}


def test_a_stack_arcane_merely_discovered_stays_with_the_manager_that_owns_it():
    portainer = section(5, "portainer", stacks=[p_stack(1, "dozzle", ["c-dozzle"])])
    arcane = section(9, "arcane", stacks=[a_project("p-x", "dozzle", ["c-dozzle"], "/data/compose/1")])
    assert shown(consolidate([portainer, arcane], Ownership())) == {5: ["dozzle"], 9: []}


def test_what_goes_in_is_not_changed_and_what_comes_out_has_no_internals():
    sections = sandbox()
    before = copy.deepcopy(sections)
    out = consolidate(sections, Ownership())
    assert sections == before, "a section can be shown again from memory"
    for s in out:
        assert not any(k.startswith("_") for k in s)
        for r in s["stacks"] + s["containers"]:
            assert not any(k.startswith("_") for k in r), r


def test_a_single_portainer_is_shown_exactly_as_before():
    only = section(5, "portainer", stacks=[p_stack(1, "dozzle", ["c-dozzle"])],
                   containers=[ctr("c-agent", "portainer_agent"),
                               ctr("c-komodo", "komodo-core-1", "/home/me/docker/komodo")])
    out = consolidate([only], Ownership())
    assert shown(out) == {5: ["dozzle", "komodo-core-1", "portainer_agent"]}
    assert not any(r["readOnly"] for r in out[0]["stacks"] + out[0]["containers"])
