"""Configuration from the environment (SPEC-public-api.md "Interface")."""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

# apps/api/openapi/public-api.yaml; the Docker image copies the openapi/ folder next to src/
DEFAULT_CONTRACT = Path(__file__).resolve().parents[3] / "openapi" / "public-api.yaml"


@dataclass(frozen=True)
class Settings:
    database_url: str
    s3_endpoint: str
    s3_bucket: str
    s3_access_key: str
    s3_secret_key: str
    gotenberg_url: str
    studio_key: str | None = None  # unset: never trust X-Jester-Client-IP
    max_request_bytes: int = 10 * 1024 * 1024
    engine_image: str = "jester/gotenberg:9.4.1-th1"
    workers: int = 2
    contract_path: Path = DEFAULT_CONTRACT
    # v1.19: large documents (SPEC-render-service.md v1.19); unset = the values before v1.19
    bind_timeout_s: float = 10.0
    queue_wait_s: float = 10.0
    max_concurrent: int = 6
    engine_timeout_s: float = 30.0
    engine_max_bytes: int = 20 * 1024 * 1024  # the engine request and the rendered HTML

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> Settings:
        env = os.environ if env is None else env
        required = {
            "database_url": "DATABASE_URL",
            "s3_endpoint": "JESTER_S3_ENDPOINT",
            "s3_bucket": "JESTER_S3_BUCKET",
            "s3_access_key": "JESTER_S3_ACCESS_KEY",
            "s3_secret_key": "JESTER_S3_SECRET_KEY",
            "gotenberg_url": "GOTENBERG_URL",
        }
        missing = [name for name in required.values() if not env.get(name)]
        if missing:
            raise RuntimeError(f"missing environment variables: {', '.join(missing)}")
        return cls(
            **{field: env[name] for field, name in required.items()},
            studio_key=env.get("JESTER_STUDIO_KEY") or None,
            max_request_bytes=int(env.get("JESTER_MAX_REQUEST_BYTES", 10 * 1024 * 1024)),
            engine_image=env.get("JESTER_ENGINE_IMAGE", "jester/gotenberg:9.4.1-th1"),
            workers=int(env.get("JESTER_API_WORKERS", 2)),
            bind_timeout_s=_positive(env, "JESTER_BIND_TIMEOUT_S", 10.0, float),
            queue_wait_s=_positive(env, "JESTER_QUEUE_WAIT_S", 10.0, float),
            max_concurrent=int(_positive(env, "JESTER_MAX_CONCURRENT", 6, int)),
            engine_timeout_s=_positive(env, "JESTER_ENGINE_TIMEOUT_S", 30.0, float),
            engine_max_bytes=int(_positive(env, "JESTER_ENGINE_MAX_BYTES", 20 * 1024 * 1024, int)),
        )

    def time_budget_warning(self) -> str | None:
        """Queue + bind + engine can outlast what a caller behind a proxy waits (HIS: Cloudflare ~100 s)."""
        total = self.queue_wait_s + self.bind_timeout_s + self.engine_timeout_s
        if total <= TIME_BUDGET_S:
            return None
        return (
            f"JESTER_QUEUE_WAIT_S + JESTER_BIND_TIMEOUT_S + JESTER_ENGINE_TIMEOUT_S = {total:g} s, "
            f"more than {TIME_BUDGET_S} s: a proxy in front may cut renders off first"
        )


TIME_BUDGET_S = 90


def _positive(env: Mapping[str, str], name: str, default: float, kind: type[float]) -> float:
    raw = env.get(name)
    if not raw:
        return default
    try:
        value = kind(raw)
    except ValueError:
        value = kind(0)
    if value <= 0:
        raise RuntimeError(f"{name} must be a positive {'whole number' if kind is int else 'number'}")
    return value
