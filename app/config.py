"""Configuration loading for Restruo.

The YAML config file is OPTIONAL. Without one, sensible defaults apply: auth
enabled (username RESTRUO_USERNAME or "admin", password from
DASHBOARD_PASSWORD), title from RESTRUO_TITLE, update checks every 6 hours.
A file at /config/config.yaml (override with CONFIG_PATH) overrides those.
Passwords are never stored in the file — the config names an environment
variable and the value is read from the process env.
"""

import os
from pathlib import Path

import yaml
from pydantic import BaseModel, Field, field_validator

SMTP_SECURITY = ("starttls", "ssl", "none")


def check_base_url(value: str) -> str:
    """http(s)://host[:port] — anything else fails here, with a reason, rather
    than when the first request to it is attempted."""
    v = (value or "").strip().rstrip("/")
    if not v.lower().startswith(("http://", "https://")) or "://" not in v or not v.split("://", 1)[1]:
        raise ValueError(f"base_url must start with http:// or https:// — got {value!r}")
    return v


class InstanceConfig(BaseModel):
    name: str
    base_url: str
    api_key: str
    verify_tls: bool = True
    # "portainer" or "arcane".
    type: str = "portainer"

    @field_validator("base_url")
    @classmethod
    def strip_trailing_slash(cls, v: str) -> str:
        return check_base_url(v)


class AuthConfig(BaseModel):
    enabled: bool = True
    username: str = Field(default_factory=lambda: _env_str("RESTRUO_USERNAME") or "admin")
    password_env: str = "DASHBOARD_PASSWORD"

    @property
    def password(self) -> str | None:
        return os.environ.get(self.password_env)


def _env_str(name: str, default: str = "") -> str:
    return os.environ.get(name, default).strip()


def _refresh_seconds_default() -> int:
    try:
        return max(0, int(_env_str("RESTRUO_REFRESH_SECONDS") or "180"))
    except ValueError:
        return 180


class UIConfig(BaseModel):
    title: str = Field(default_factory=lambda: _env_str("RESTRUO_TITLE") or "Restruo")
    auth: AuthConfig = Field(default_factory=AuthConfig)
    # Auto-refresh cadence for the open dashboard (stack/container state only,
    # never registry scans). 0 disables.
    refresh_seconds: int = Field(default_factory=_refresh_seconds_default, ge=0)


# Tags that name a channel rather than a version, so they move under you.
# A tag containing a digit is a version the author chose to pin to
# (postgres:16-alpine, app:2026.07.2) and is deliberately left alone.
MOVING_TAGS = "latest,lts,stable,release,edge,main,master,nightly,rolling,dev"


def _floating_tags_default() -> list[str]:
    # An empty variable is the same as an unset one: a compose file that
    # passes every setting through as ${VAR:-} must not switch checks off.
    raw = _env_str("RESTRUO_FLOATING_TAGS") or MOVING_TAGS
    return [tag.strip() for tag in raw.split(",") if tag.strip()]


def _env_flag(name: str) -> bool:
    return _env_str(name).lower() in ("1", "true", "yes", "on")


def _registry_auth_default() -> dict[str, str]:
    """RESTRUO_REGISTRY_AUTH="ghcr.io=user:token,registry.lan=user:pw" — logins
    used when checking private images for updates."""
    out: dict[str, str] = {}
    for entry in os.environ.get("RESTRUO_REGISTRY_AUTH", "").split(","):
        host, _, creds = entry.strip().partition("=")
        if host and ":" in creds:
            out[host] = creds
    return out


class UpdatesConfig(BaseModel):
    enabled: bool = True
    interval_hours: float = Field(default=6, gt=0)
    # Tags treated as "floating" (checked against the registry). Anything else
    # is considered pinned. Some projects use rolling tags besides latest,
    # e.g. immich's :release.
    floating_tags: list[str] = Field(default_factory=_floating_tags_default)
    # Also check tags that name a version (mariadb:10.11, postgres:16-alpine).
    # Such a tag is republished under the same name for patch releases and
    # base-image fixes, so "the tag did not change" does not mean "the image
    # did not". Off by default: a version tag is left alone unless asked.
    check_version_tags: bool = Field(
        default_factory=lambda: _env_flag("RESTRUO_CHECK_VERSION_TAGS")
    )
    # host -> "username:token"
    registry_auth: dict[str, str] = Field(default_factory=_registry_auth_default)

    @field_validator("registry_auth")
    @classmethod
    def logins_have_a_user_and_a_secret(cls, value: dict[str, str]) -> dict[str, str]:
        for host, creds in value.items():
            if ":" not in (creds or ""):
                raise ValueError(
                    f"registry_auth for {host!r} must be 'username:token' — got no colon"
                )
        return value

    @field_validator("interval_hours")
    @classmethod
    def sane_interval(cls, value: float) -> float:
        if value < 0.1:
            raise ValueError("updates.interval_hours must be at least 0.1")
        return value


# Setting a server by hand is the boring part, and the address already says
# which one it is. Ports are 587/STARTTLS for all of these.
SMTP_HOSTS = {
    "gmail.com": "smtp.gmail.com",
    "googlemail.com": "smtp.gmail.com",
    "outlook.com": "smtp-mail.outlook.com",
    "hotmail.com": "smtp-mail.outlook.com",
    "live.com": "smtp-mail.outlook.com",
    "yahoo.com": "smtp.mail.yahoo.com",
    "icloud.com": "smtp.mail.me.com",
    "me.com": "smtp.mail.me.com",
    "fastmail.com": "smtp.fastmail.com",
}


def _smtp_host_default() -> str:
    """An explicit host wins; otherwise infer it from the account's domain, so
    a known provider needs only an address and password."""
    explicit = _env_str("RESTRUO_SMTP_HOST")
    if explicit:
        return explicit
    domain = _env_str("RESTRUO_SMTP_USER").rpartition("@")[2].lower()
    return SMTP_HOSTS.get(domain, "")


def _recipients_default() -> list[str]:
    """Default to mailing yourself — the usual case for a homelab."""
    listed = [a.strip() for a in _env_str("RESTRUO_EMAIL_TO").split(",") if a.strip()]
    if listed:
        return listed
    account = _env_str("RESTRUO_SMTP_USER")
    return [account] if "@" in account else []


class EmailConfig(BaseModel):
    """Outbound-only notifications: nothing has to be exposed to send mail."""
    host: str = Field(default_factory=_smtp_host_default)
    port: int = Field(default_factory=lambda: int(_env_str("RESTRUO_SMTP_PORT") or 587), ge=1, le=65535)
    username: str = Field(default_factory=lambda: _env_str("RESTRUO_SMTP_USER"))
    password_env: str = "RESTRUO_SMTP_PASSWORD"
    sender: str = Field(default_factory=lambda: _env_str("RESTRUO_EMAIL_FROM"))
    recipients: list[str] = Field(default_factory=_recipients_default)
    # starttls (587, the usual), ssl (465), or none.
    security: str = Field(
        default_factory=lambda: _env_str("RESTRUO_SMTP_SECURITY", "starttls"),
        validate_default=True,
    )

    @field_validator("security")
    @classmethod
    def known_security(cls, value: str) -> str:
        """A typo here must not quietly mean plaintext. Only `none` does."""
        normalized = (value or "starttls").strip().lower()
        if normalized not in SMTP_SECURITY:
            raise ValueError(
                f"RESTRUO_SMTP_SECURITY must be one of {', '.join(SMTP_SECURITY)} — got {value!r}"
            )
        return normalized

    @property
    def password(self) -> str:
        return os.environ.get(self.password_env, "")

    @property
    def from_address(self) -> str:
        return self.sender or self.username

    @property
    def configured(self) -> bool:
        return bool(self.host and self.recipients and self.from_address)


def _owner_paths_default() -> dict[str, list[str]]:
    """RESTRUO_OWNER_PATHS="arcane=/srv/arcane/projects,komodo=/opt/komodo/stacks"
    — directories a manager keeps its compose projects in, added to the ones
    each uses out of the box."""
    out: dict[str, list[str]] = {}
    for entry in _env_str("RESTRUO_OWNER_PATHS").split(","):
        owner, _, path = entry.strip().partition("=")
        if owner.strip() and path.strip():
            out.setdefault(owner.strip().lower(), []).append(path.strip())
    return out


class OwnershipConfig(BaseModel):
    """Which manager deployed a compose project is read from the directory it
    was deployed from (see app/ownership.py). Each manager's usual directory
    is built in; these are added to them, for an install that moved one. An
    Arcane instance also reports its own, so it rarely needs listing here."""
    paths: dict[str, list[str]] = Field(
        default_factory=_owner_paths_default, validate_default=True)

    @field_validator("paths")
    @classmethod
    def known_owners_and_real_paths(cls, value: dict[str, list[str]]) -> dict[str, list[str]]:
        managers = ("portainer", "arcane", "komodo")
        for owner, paths in value.items():
            if owner not in managers:
                raise ValueError(
                    f"RESTRUO_OWNER_PATHS names {owner!r}; it must be one of {', '.join(managers)}"
                )
            for path in paths:
                if not path.startswith("/") or path.rstrip("/") == "":
                    raise ValueError(
                        f"RESTRUO_OWNER_PATHS: {path!r} for {owner} must be an absolute "
                        "directory, and not the root"
                    )
        return value


DEFAULT_CONFIG_PATH = "/config/config.yaml"
DEFAULT_DATA_PATH = "/data/instances.json"
LOG_LEVELS = ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL")


class AppConfig(BaseModel):
    # Optional seed list: imported into the instance store on first start,
    # then managed from the settings UI.
    instances: list[InstanceConfig] = Field(default_factory=list)
    ui: UIConfig = Field(default_factory=UIConfig)
    updates: UpdatesConfig = Field(default_factory=UpdatesConfig)
    email: EmailConfig = Field(default_factory=EmailConfig)
    ownership: OwnershipConfig = Field(default_factory=OwnershipConfig)
    # Where the instance list lives; the session secret and the record of
    # what has been emailed sit beside it.
    data_path: str = Field(default_factory=lambda: _env_str("DATA_PATH") or DEFAULT_DATA_PATH)
    log_level: str = Field(
        default_factory=lambda: _env_str("RESTRUO_LOG_LEVEL") or "INFO", validate_default=True
    )
    # Image the update helper runs from. Empty means this build's own image.
    helper_image: str = Field(default_factory=lambda: _env_str("RESTRUO_HELPER_IMAGE"))
    # The commit this image was built from; set by the build, not by hand.
    version: str = Field(default_factory=lambda: _env_str("RESTRUO_VERSION") or "dev")

    @field_validator("log_level")
    @classmethod
    def known_log_level(cls, value: str) -> str:
        normalized = (value or "INFO").strip().upper()
        if normalized not in LOG_LEVELS:
            raise ValueError(
                f"RESTRUO_LOG_LEVEL must be one of {', '.join(LOG_LEVELS)} — got {value!r}"
            )
        return normalized


def load_config(path: str | None = None) -> AppConfig:
    config_path = Path(path or os.environ.get("CONFIG_PATH", DEFAULT_CONFIG_PATH))
    raw = {}
    if config_path.is_file():
        with config_path.open() as f:
            raw = yaml.safe_load(f) or {}
    config = AppConfig.model_validate(raw)

    if config.ui.auth.enabled and not config.ui.auth.password:
        raise ValueError(
            f"Dashboard auth is enabled but the environment variable "
            f"'{config.ui.auth.password_env}' is not set. Set it, or disable "
            "auth via a config file (ui.auth.enabled: false)."
        )
    return config
