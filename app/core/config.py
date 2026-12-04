from typing import Literal

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore", hide_input_in_errors=True)

    database_url: str = Field(repr=False)
    jwt_secret: SecretStr = Field(min_length=1)
    jwt_algorithm: str = "HS256"
    materiales_base_url: str
    materiales_api_key: SecretStr = SecretStr("")
    materiales_nombre_formula_es_referencia: bool = False
    materiales_formula_por_referencia: dict[str, str] = Field(default_factory=dict)
    inventario_base_url: str
    inventario_api_key: SecretStr = SecretStr("")
    inventario_producto_por_referencia: dict[str, str] = Field(default_factory=dict)
    inventario_tercero_por_tipo: dict[str, str] = Field(default_factory=dict)
    notificaciones_base_url: str
    external_timeout_seconds: float = 5
    utc_offset_hours: int = Field(default=-5, ge=-23, le=23)
    external_mode: Literal["mock", "http"] = "mock"
    callback_api_key: SecretStr
    notificaciones_api_key: SecretStr = SecretStr("")
    notificaciones_callback_secret: SecretStr = SecretStr("")
    fabricacion_callback_url: str = ""
    api_host: str = "0.0.0.0"
    api_port: int

    @property
    def allowed_roles(self) -> set[str]:
        return {"FABRICANTE", "GERENTE_FABRICACION", "ENCARGADO_ENSAMBLAJE"}


settings = Settings() # type: ignore[call-arg]
