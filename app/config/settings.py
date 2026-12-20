from functools import lru_cache
from typing import Literal

# pyrefly: ignore [missing-import]
from pydantic import model_validator
# pyrefly: ignore [missing-import]
from pydantic_settings import BaseSettings


class Settings(BaseSettings):
    ENV: Literal["development", "production"] = "development"


    DEFAULT_SECRET_KEY: str = "ytconverter2024"


    DOWNLOAD_DIR: str = "downloads"
    MAX_FILE_AGE_HOURS: int = 1


    RATE_LIMIT_PER_MINUTE: int = 30


    FFMPEG_BIN: str = "ffmpeg"
    COOKIES_FILE: str = ""
    COOKIES_FROM_BROWSER: str = ""
    BGUTIL_PROVIDER_URL: str = "http://127.0.0.1:4416"
    PROXY_URL: str = ""
    USER_AGENT: str = ""


    HOST: str = "0.0.0.0"
    PORT: int = 6670
    WORKERS: int = 1
    DEBUG: bool = False


    ALLOWED_ORIGINS: list[str] = ["*"]

    @model_validator(mode="before")
    @classmethod
    def _parse_allowed_origins(cls, data: any) -> any:
        if isinstance(data, dict):
            origins = data.get("ALLOWED_ORIGINS")
            if origins is not None:
                if isinstance(origins, str):
                    import json
                    try:
                        origins_list = json.loads(origins)
                    except json.JSONDecodeError:
                        origins_list = [o.strip() for o in origins.split(",") if o.strip()]
                elif isinstance(origins, list):
                    origins_list = origins
                else:
                    origins_list = []
                data["ALLOWED_ORIGINS"] = [o.rstrip("/") for o in origins_list]
        return data

    @model_validator(mode="after")
    def _enforce_production_security(self) -> "Settings":
        if self.ENV == "production":
            if self.DEFAULT_SECRET_KEY == "ytconverter2024":
                raise ValueError("DEFAULT_SECRET_KEY must be changed from the default in production")
            if self.ALLOWED_ORIGINS == ["*"]:
                raise ValueError("ALLOWED_ORIGINS must not be ['*'] in production")
            if self.DEBUG:
                raise ValueError("DEBUG must be False in production")
        return self

    model_config = {"env_file": ".env", "env_file_encoding": "utf-8"}


@lru_cache()
def get_settings() -> Settings:
    return Settings()


settings = get_settings()
