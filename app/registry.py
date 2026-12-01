"""Container-registry client for update checks.

Detecting a newer "latest" is a digest comparison: the tag is a floating
pointer, so we HEAD the registry's manifest for the tag and compare its digest
against the digest of the image currently on the machine. Works anonymously
against Docker Hub, ghcr.io, lscr.io and any other v2 registry that supports
token auth.
"""

import ipaddress
import logging
import re
from dataclasses import dataclass
from urllib.parse import urlsplit

import httpx

from . import timing
from .errors import RegistryError

logger = logging.getLogger("restruo.registry")

# Accept both manifest lists (multi-arch) and single manifests so the returned
# Docker-Content-Digest matches what `docker pull` records in RepoDigests.
MANIFEST_ACCEPT = ", ".join(
    [
        "application/vnd.docker.distribution.manifest.list.v2+json",
        "application/vnd.oci.image.index.v1+json",
        "application/vnd.docker.distribution.manifest.v2+json",
        "application/vnd.oci.image.manifest.v1+json",
    ]
)

_CHALLENGE_FIELD_RE = re.compile(r'(\w+)="([^"]*)"')
_DIGEST_RE = re.compile(r"sha256:[0-9a-f]{64}")

# A Docker engine names its CPU the kernel's way; images and registries use
# Go's names, with the ARM generation as a separate "variant".
_ARCHITECTURES = {
    "x86_64": ("amd64", ""), "amd64": ("amd64", ""),
    "aarch64": ("arm64", ""), "arm64": ("arm64", ""),
    "armv7l": ("arm", "v7"), "armv6l": ("arm", "v6"), "arm": ("arm", ""),
    "i386": ("386", ""), "i686": ("386", ""), "386": ("386", ""),
    "ppc64le": ("ppc64le", ""), "s390x": ("s390x", ""), "riscv64": ("riscv64", ""),
}


@dataclass(frozen=True)
class Platform:
    """What a host runs: the one image in a multi-platform tag it would use."""
    os: str
    architecture: str
    variant: str = ""


def platform_of(os_name, architecture, variant="") -> Platform | None:
    """The platform a Docker engine (info: OSType, Architecture) or an image
    (inspect: Os, Architecture, Variant) says it is; None when it does not say
    or names a CPU this does not know."""
    known = _ARCHITECTURES.get(str(architecture or "").lower())
    if not os_name or known is None:
        return None
    arch, implied = known
    return Platform(str(os_name).lower(), arch, str(variant or "") or implied)


def is_digest(value) -> bool:
    return isinstance(value, str) and bool(_DIGEST_RE.fullmatch(value))


@dataclass(frozen=True)
class ImageRef:
    raw: str
    registry: str
    repository: str
    tag: str
    pinned_digest: bool


def parse_image_ref(raw: str) -> ImageRef | None:
    """Parse a compose `image:` value. Returns None for values we can't
    reason about (e.g. unresolved ${VAR} interpolation)."""
    s = raw.strip()
    if not s or "$" in s:
        return None

    pinned_digest = "@" in s
    if pinned_digest:
        s = s.partition("@")[0]

    first, _, rest = s.partition("/")
    if rest and ("." in first or ":" in first or first == "localhost"):
        registry, name = first, rest
    else:
        registry, name = "docker.io", s

    last_segment = name.rsplit("/", 1)[-1]
    if ":" in last_segment:
        name, _, tag = name.rpartition(":")
    else:
        tag = "latest"

    if registry == "docker.io" and "/" not in name:
        name = f"library/{name}"  # official images live under library/

    if not name:
        return None
    return ImageRef(raw=raw, registry=registry, repository=name, tag=tag,
                    pinned_digest=pinned_digest)


def _is_public_host(host: str) -> bool:
    """A host on the public internet, as far as the name alone can tell.
    Loopback, private and link-local addresses, bare names and local
    suffixes are not somewhere a registry's token service lives."""
    try:
        return ipaddress.ip_address(host).is_global
    except ValueError:
        pass
    if "." not in host:
        return False
    return not host.endswith((".local", ".localhost", ".internal", ".lan", ".home", ".arpa"))


def realm_policy(realm: str, registry: str, with_credentials: bool) -> tuple[bool, bool, str]:
    """Decide what to do with the token realm a registry's challenge names.

    Returns (fetch, send_credentials, reason). The realm is whatever the
    registry said it was, so it gets no trust it has not earned: it must be
    HTTPS, and either the registry's own host or a public one — never
    something on this network. A configured login goes only to the
    registry's own host, with Docker Hub's auth.docker.io the one exception.
    """
    parts = urlsplit(realm)
    host = (parts.hostname or "").lower()
    registry_host = registry.split(":")[0].lower()
    if parts.scheme != "https" or not host:
        return False, False, f"token realm {realm!r} is not an https URL"
    if host != registry_host and not _is_public_host(host):
        return False, False, f"token realm {realm!r} is not a public host"
    own = {registry_host} | ({"auth.docker.io"} if registry_host == "docker.io" else set())
    if with_credentials and host not in own:
        return True, False, f"realm {host} is not {registry_host}; login withheld"
    return True, with_credentials, ""


class RegistryClient:
    def __init__(
        self,
        transport: httpx.AsyncBaseTransport | None = None,
        credentials: dict[str, tuple[str, str]] | None = None,
    ):
        kwargs = {} if transport is None else {"transport": transport}
        self._client = httpx.AsyncClient(timeout=timing.REGISTRY_TIMEOUT, **kwargs)
        self._tokens: dict[tuple[str, str], str] = {}
        # Per-registry login, so private images can be checked too. Keyed by the
        # name as written in the image (ghcr.io, docker.io, …).
        self._credentials = credentials or {}

    async def aclose(self) -> None:
        await self._client.aclose()

    @staticmethod
    def _api_host(ref: ImageRef) -> str:
        # Docker Hub's registry API lives on a different host than its name.
        return "registry-1.docker.io" if ref.registry == "docker.io" else ref.registry

    async def _manifest(self, method: str, ref: ImageRef, reference: str) -> httpx.Response:
        """Ask for a manifest by tag or digest, logging in if the registry
        wants a token first."""
        host = self._api_host(ref)
        url = f"https://{host}/v2/{ref.repository}/manifests/{reference}"
        headers = {"Accept": MANIFEST_ACCEPT}

        token = self._tokens.get((host, ref.repository))
        if token:
            headers["Authorization"] = f"Bearer {token}"
        response = await self._client.request(method, url, headers=headers)

        if response.status_code == 401:
            challenge = response.headers.get("www-authenticate", "")
            token = await self._fetch_token(challenge, ref)
            if len(self._tokens) >= 256:
                self._tokens.pop(next(iter(self._tokens)))  # oldest first
            self._tokens[(host, ref.repository)] = token
            headers["Authorization"] = f"Bearer {token}"
            response = await self._client.request(method, url, headers=headers)
        return response

    async def get_platform_digest(self, ref: ImageRef, reference: str, platform: Platform) -> str:
        """The digest of the one image `reference` holds for `platform`.

        A tag on a multi-platform image points at an index: a list of images,
        one per platform, plus attestations. The index is republished whenever
        any entry changes, so its digest moves even when the image a given
        host would run is byte-for-byte the same. This looks inside.
        `reference` is the ref's tag or a sha256 digest; a single-platform
        manifest is its own answer.
        """
        if reference != ref.tag and not is_digest(reference):
            raise RegistryError(f"not a tag or digest of {ref.repository}: {reference[:80]!r}")
        host = self._api_host(ref)
        response = await self._manifest("GET", ref, reference)
        if response.status_code != 200:
            raise RegistryError(
                f"{host} returned {response.status_code} for {ref.repository}@{reference[:19]}",
                status_code=response.status_code,
            )
        try:
            body = response.json()
        except ValueError:
            raise RegistryError(f"{host} returned no manifest for {ref.repository}@{reference[:19]}")
        entries = body.get("manifests") if isinstance(body, dict) else None
        if not isinstance(entries, list):
            digest = response.headers.get("docker-content-digest") or \
                (reference if is_digest(reference) else "")
            if not digest:
                raise RegistryError(f"{host} returned no digest for {ref.repository}:{reference}")
            return digest
        same_cpu = [
            e for e in entries
            if isinstance(e, dict) and isinstance(e.get("platform"), dict)
            and e["platform"].get("os") == platform.os
            and e["platform"].get("architecture") == platform.architecture
            and is_digest(e.get("digest"))
        ]
        # arm64 is "v8" to some publishers and unmarked to others: an exact
        # variant wins, and a lone candidate is taken as it is.
        exact = [e for e in same_cpu if (e["platform"].get("variant") or "") == platform.variant]
        chosen = exact or (same_cpu if len(same_cpu) == 1 else [])
        if not chosen:
            raise RegistryError(
                f"{ref.repository}@{reference[:19]} has no image for "
                f"{platform.os}/{platform.architecture}")
        return chosen[0]["digest"]

    async def get_remote_digest(self, ref: ImageRef) -> str:
        host = self._api_host(ref)
        response = await self._manifest("HEAD", ref, ref.tag)

        if response.status_code != 200:
            raise RegistryError(
                f"{host} returned {response.status_code} for {ref.repository}:{ref.tag}",
                status_code=response.status_code,
            )
        digest = response.headers.get("docker-content-digest")
        if not digest:
            raise RegistryError(f"{host} returned no digest for {ref.repository}:{ref.tag}")
        return digest

    async def _fetch_token(self, challenge: str, ref: ImageRef) -> str:
        fields = dict(_CHALLENGE_FIELD_RE.findall(challenge))
        realm = fields.get("realm")
        if not challenge.lower().startswith("bearer") or not realm:
            raise RegistryError(f"unsupported auth challenge from {ref.registry}")
        params = {"scope": fields.get("scope") or f"repository:{ref.repository}:pull"}
        if fields.get("service"):
            params["service"] = fields["service"]
        # With credentials the token comes back scoped to private repos too.
        auth = self._credentials.get(ref.registry)
        fetch, send, reason = realm_policy(realm, ref.registry, auth is not None)
        if not fetch:
            raise RegistryError(f"{ref.registry}: {reason}")
        if auth is not None and not send:
            logger.warning("%s: %s", ref.registry, reason)
            auth = None
        response = await self._client.get(realm, params=params, auth=auth)
        if response.status_code != 200:
            raise RegistryError(
                f"token request to {realm} failed ({response.status_code})",
                status_code=response.status_code,
            )
        body = response.json()
        token = body.get("token") or body.get("access_token")
        if not token:
            raise RegistryError(f"no token in response from {realm}")
        return token
