import os
from dataclasses import dataclass
from urllib.parse import urlsplit

from kontur.contracts.ports import Mode


@dataclass(frozen=True, repr=False)
class Settings:
    database_url: str
    mode: Mode
    max_parallel: int
    operator_id: str
    log_level: str
    endpoint: str
    model: str
    api_key: str
    tool_env: dict[str, str]
    max_report_chars: int = 50_000
    host: str = "127.0.0.1"
    port: int = 8000

    @classmethod
    def load(cls, env=None):
        env = os.environ if env is None else env

        def required(name):
            value = env.get(name, "").strip()
            if not value:
                raise ValueError(f"Missing {name}")
            return value

        def endpoint(name):
            value = required(name)
            url = urlsplit(value)
            if url.scheme != "https" or not url.hostname or url.username is not None:
                raise ValueError(f"Invalid {name}")
            return value

        database_url = required("DATABASE_URL")
        mode = env.get("AGENT_MODE", "demo")
        if mode not in ("demo", "live"):
            raise ValueError("Invalid AGENT_MODE")
        parallel = int(env.get("MAX_PARALLEL", "3"))
        if not 1 <= parallel <= 8:
            raise ValueError("Invalid MAX_PARALLEL")
        actor = env.get("OPERATOR_ID", "local-operator").strip()
        if not actor:
            raise ValueError("Invalid OPERATOR_ID")
        level = env.get("LOG_LEVEL", "INFO").upper()
        if level not in ("DEBUG", "INFO", "WARNING", "ERROR"):
            raise ValueError("Invalid LOG_LEVEL")

        # Never pass the orchestrator's environment to the tools process.
        tool_env = {key: env[key] for key in ("SYSTEMROOT", "PATH", "TEMP", "TMP") if key in env}
        tool_env["AGENT_MODE"] = mode
        model_url = model = api_key = ""
        if mode == "live":
            model_url = endpoint("LLM_ENDPOINT")
            model = required("LLM_MODEL")
            api_key = required("LLM_API_KEY")
            backend = env.get("SEARCH_BACKEND", "provider")
            if backend not in {"provider", "arctic_shift", "deepseek"}:
                raise ValueError("Invalid SEARCH_BACKEND")
            if "SEARCH_BACKEND" in env:
                tool_env["SEARCH_BACKEND"] = backend
            if backend in {"provider", "deepseek"} and (
                backend == "deepseek" or env.get("SEARCH_ENDPOINT") or env.get("SEARCH_API_KEY")
            ):
                tool_env["SEARCH_ENDPOINT"] = endpoint("SEARCH_ENDPOINT")
                tool_env["SEARCH_API_KEY"] = required("SEARCH_API_KEY")
        maximum = int(env.get("MAX_REPORT_CHARS", "50000"))
        port = int(env.get("KONTUR_PORT", "8000"))
        if not 1 <= maximum <= 150_000 or not 1 <= port <= 65535:
            raise ValueError("Invalid report limit or port")
        return cls(
            database_url,
            mode,
            parallel,
            actor,
            level,
            model_url,
            model,
            api_key,
            tool_env,
            maximum,
            env.get("KONTUR_HOST", "127.0.0.1"),
            port,
        )
