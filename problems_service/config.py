from pathlib import Path
from typing import Annotated, Literal
from urllib.parse import urlsplit

from pydantic import AnyHttpUrl, Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict


class Config(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="PROBLEMS_", extra="ignore", hide_input_in_errors=True)

    env: Literal["development", "production"] = "development"
    solved_enabled: bool = False
    solved_client_id: str = ""
    solved_client_secret: SecretStr | None = None
    solved_judge_id: str = "zoj"
    solved_webhook_secret: SecretStr | None = None
    solved_problem_ids: Annotated[frozenset[str] | Literal["all"], NoDecode] = frozenset()

    @field_validator("solved_problem_ids", mode="before")
    @classmethod
    def parse_problem_ids(cls, value):
        if value == "all" or value == frozenset():
            return value
        if isinstance(value, str):
            items = [s.strip() for s in value.split(",")] if value.strip() else []
            if (len(items) <= 10 and len(set(items)) == len(items)
                    and all(1 <= len(s) <= 16 and s.isascii() and s.isdecimal()
                            and not s.startswith("0") for s in items)):
                return frozenset(items)
        raise ValueError("Expected up to ten distinct ZOJ problem numbers, an empty value or 'all'")

    def allows_solved_problem(self, number: int | str) -> bool:
        return self.solved_problem_ids == "all" or str(number) in self.solved_problem_ids

    lsp_enabled: bool = Field(default=False, validation_alias="LSP_ENABLED")
    lsp_signing_key: SecretStr | None = Field(default=None, validation_alias="LSP_SIGNING_KEY")
    lsp_ws_url: str = Field(default="", validation_alias="LSP_WS_URL")

    @model_validator(mode="after")
    def validate_lsp(self):
        if self.lsp_enabled:
            from zoj_lsp_auth import validate_configuration
            validate_configuration(secret=self.lsp_signing_key.get_secret_value() if self.lsp_signing_key else "",
                origin=self.site_origin, web_socket_url=self.lsp_ws_url, production=self.env == "production",
                other_secrets=[key.get_secret_value() for key in (self.sso_client_secret, self.judge_token, self.core_judge_token,
                    self.editor_secret, self.core_admin_token) if key])
        return self
    release_sha: str = Field(default="development", pattern=r"^(?:development|[0-9a-f]{40})$")
    process_role: Literal["all", "api"] = "all"
    schema_signature: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    archive_uuid: str | None = Field(default=None, pattern=r"^[0-9a-f-]{36}$")
    data_dir: Path = Path("./problems-data")
    sso_api_url: AnyHttpUrl | None = None
    sso_client_secret: SecretStr | None = None
    core_admin_token: SecretStr | None = None
    sso_cookie_domain: str | None = None
    sso_cookie_secure: bool = False
    site_origin: str = "https://problems.zoj.kr"
    identity_api: AnyHttpUrl = "http://127.0.0.1:8100/api"
    judge_api: AnyHttpUrl = "http://127.0.0.1:8100/api"
    judge_token: SecretStr | None = None
    core_judge_api_url: AnyHttpUrl | None = None
    core_judge_token: SecretStr | None = None
    core_judge_ca_file: Path | None = None
    editor_secret: SecretStr | None = None
    public_api: AnyHttpUrl = "http://127.0.0.1:8073/api"
    cors_origins: str = "http://localhost:5173"

    @field_validator("core_judge_ca_file", mode="before")
    @classmethod
    def optional_ca_file(cls, value):
        return None if value in {None, ""} else value

    @model_validator(mode="after")
    def validate_sso(self):
        secret = self.sso_client_secret.get_secret_value() if self.sso_client_secret else ""
        if self.sso_api_url is not None or secret:
            url = self.sso_api_url
            if (url is None or len(secret) < 32 or (url.path or "").rstrip("/") != "/api"
                    or url.username is not None or url.password is not None or url.query is not None or url.fragment is not None):
                raise ValueError("Set a shared SSO API URL ending in /api and a dedicated Problems secret of at least 32 characters")
        return self

    @model_validator(mode="after")
    def validate_core_judge(self):
        url = self.core_judge_api_url
        token = self.core_judge_token.get_secret_value() if self.core_judge_token else ""
        if url is None and not token:
            return self
        if (
            url is None or len(token) < 32 or (url.path or "").rstrip("/") != "/api"
            or url.username is not None or url.password is not None
            or url.query is not None or url.fragment is not None
        ):
            raise ValueError("Set a Core judge API URL ending in /api and a dedicated token of at least 32 characters")
        return self

    @model_validator(mode="after")
    def validate_production(self):
        if self.env != "production":
            return self
        if self.process_role == "api" and self.schema_signature is None:
            raise ValueError("Production HTTP-only startup requires a verified database schema signature")
        if self.sso_api_url is None or self.core_judge_api_url is None:
            raise ValueError("Production Problems requires shared SSO and Core Judge; Contest fallback is disabled")
        if self.core_judge_api_url.scheme != "https":
            raise ValueError("Production Core Judge requires verified HTTPS")
        if self.core_judge_ca_file is not None and not self.core_judge_ca_file.is_file():
            raise ValueError("The configured Core Judge CA file must exist")
        keys = (self.sso_client_secret, self.core_judge_token, self.editor_secret, self.core_admin_token)
        values = [key.get_secret_value() if key else "" for key in keys]
        if any(len(value) < 32 for value in values) or len(set(values)) != len(values):
            raise ValueError("Production needs different SSO, Core Judge, Editor bridge and Core Admin secrets of at least 32 characters")
        if self.solved_enabled:
            if self.solved_judge_id != "zoj" or not self.solved_client_id.strip() or not self.solved_client_secret:
                raise ValueError("Configure the zoj judge and solved.ac client credentials before activation")
            for key in (self.solved_client_secret, self.solved_webhook_secret):
                if key:
                    if key.get_secret_value() in values:
                        raise ValueError("Use dedicated solved.ac credentials")
                    values.append(key.get_secret_value())
        site = urlsplit(self.site_origin)
        api = urlsplit(str(self.public_api))
        if (site.scheme != "https" or not site.hostname or site.username is not None or site.password is not None
                or site.path not in {"", "/"} or site.query or site.fragment
                or any(character.isspace() or character == "\\" for character in self.site_origin)):
            raise ValueError("Production needs a fixed HTTPS Problems site origin without a path")
        if api.scheme != "https" or not api.hostname or api.username is not None or api.password is not None or api.query or api.fragment:
            raise ValueError("Production needs a fixed HTTPS browser API URL")
        domain = self.sso_cookie_domain.lstrip(".").lower() if self.sso_cookie_domain else ""
        if not self.sso_cookie_secure or not domain or (site.hostname != domain and not site.hostname.endswith("." + domain)):
            raise ValueError("Production needs secure SSO cookies and a cookie domain covering the Problems site")
        allowed = [origin.strip().rstrip("/") for origin in self.cors_origins.split(",") if origin.strip()]
        if self.site_origin.rstrip("/") not in allowed or "*" in allowed:
            raise ValueError("Production CORS must explicitly include the Problems HTTPS site origin")
        return self


settings = Config()
