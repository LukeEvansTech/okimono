"""Settings from the environment. Every value has a default that works on a laptop."""

from __future__ import annotations

from dataclasses import dataclass
from ipaddress import ip_address
from pathlib import Path

from fieldkit.config import Common, env_bool, env_int, env_str


@dataclass(frozen=True)
class Settings:
    common: Common
    # One sweep a day; the mail goes out at the end of a sweep that found something to show.
    schedule: str
    # Most new listings judged in one sweep; the rest stay new for the next one. Also the most
    # stored listings, of those a shop no longer shows, that a sweep takes up again per shop:
    # so many still owed a verdict or a mail, and so many renamed.
    judge_cap: int
    # Most "same statue?" questions the model is asked in one sweep or one `twins` run.
    twin_cap: int
    # Names the pages answer to besides the public URL's, comma-separated. With neither set,
    # any Host is answered.
    allowed_hosts: str
    # The address `serve` listens on. The Dockerfile sets it, so the container is reachable.
    bind_address: str
    # Register a phone only to the account the gateway verified (`accounts.py`).
    require_account: bool

    @property
    def img_dir(self) -> Path:
        return self.common.data_dir / "img"


def _bind_address() -> str:
    """`OKIMONO_BIND`, by default this machine only. A value that is not an IP address
    stops the app at start-up."""
    raw = env_str("OKIMONO_BIND", "127.0.0.1")
    try:
        ip_address(raw)
    except ValueError:
        raise ValueError(f"OKIMONO_BIND is not an IP address: {raw}") from None
    return raw


def load() -> Settings:
    s = Settings(
        common=Common.load("OKIMONO"),
        schedule=env_str("OKIMONO_SCHEDULE", "0 7 * * *"),
        judge_cap=env_int("OKIMONO_JUDGE_CAP", 80),
        twin_cap=env_int("OKIMONO_TWIN_CAP", 40),
        allowed_hosts=env_str("OKIMONO_ALLOWED_HOSTS"),
        bind_address=_bind_address(),
        require_account=env_bool("APNS_REQUIRE_ACCOUNT", False),
    )
    s.img_dir.mkdir(parents=True, exist_ok=True)
    return s
