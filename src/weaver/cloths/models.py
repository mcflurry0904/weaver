from collections.abc import Mapping
from typing import Annotated, Literal, Self

from jsonschema import Draft202012Validator, SchemaError
from pydantic import (
    AnyHttpUrl,
    BaseModel,
    ConfigDict,
    Field,
    JsonValue,
    field_validator,
    model_validator,
)
from referencing import Registry
from referencing.exceptions import Unresolvable

Identifier = Annotated[str, Field(pattern=r"^[A-Za-z0-9_][A-Za-z0-9_-]*$")]
Schema = dict[str, JsonValue]


def check_params(schema: Schema, params: Mapping[str, object]) -> None:
    # Provider 提供的 JSON Schema 不能触发外部网络读取。
    validator = Draft202012Validator(schema, registry=Registry())
    try:
        error = next(validator.iter_errors(params), None)
    except Unresolvable as exc:
        raise ValueError("参数约束包含无法解析的引用") from exc
    if error:
        raise ValueError(f"参数不符合声明的格式，{error.message}")


class Wire(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)


class Skill(Wire):
    skill: Identifier
    label: str = Field(min_length=1)
    parameters: Schema


class Cloth(Wire):
    cloth_id: Identifier
    label: str = Field(min_length=1)
    description: str = ""
    routes: list[Identifier] = Field(min_length=1)
    default_route: Identifier
    params_schema: Schema = {"type": "object", "properties": {}, "additionalProperties": False}
    skills: list[Skill] = Field(default_factory=list)
    internal: bool = False

    @model_validator(mode="after")
    def check_manifest(self) -> Self:
        if self.default_route not in self.routes or len(set(self.routes)) != len(self.routes):
            raise ValueError("默认路由无效或路由重复")
        if len({s.skill for s in self.skills}) != len(self.skills):
            raise ValueError("技能重复")
        try:
            for schema in [self.params_schema, *(s.parameters for s in self.skills)]:
                Draft202012Validator.check_schema(schema)
        except SchemaError as exc:
            raise ValueError("无效的 JSON Schema") from exc
        return self


class ProviderRegistration(Wire):
    provider_id: str = Field(pattern=r"^[a-zA-Z0-9_-][a-zA-Z0-9_.-]*$")
    name: str = Field(min_length=1)
    base_url: str
    ttl_sec: int = Field(gt=0)
    slot_bindings: list[str]
    cloths: list[Cloth]

    @field_validator("base_url")
    @classmethod
    def normalize(cls, value: str) -> str:
        url = AnyHttpUrl(value)
        if url.username or url.password or url.query is not None or url.fragment is not None:
            raise ValueError("服务地址不能携带凭据、查询串或片段")
        return str(url).rstrip("/")

    @field_validator("cloths")
    @classmethod
    def unique(cls, value: list[Cloth]) -> list[Cloth]:
        if len({c.cloth_id for c in value}) != len(value):
            raise ValueError("布匹 ID 重复")
        return value


class MountRequest(Wire):
    cloth_id: str
    route: str | None = None
    seed: int = 42
    params: dict[str, str] = Field(default_factory=dict)


class MountChoice(MountRequest):
    provider_id: str


class MountedClothState(Wire):
    mounted: Literal[True]
    slot_id: str
    cloth_id: str
    route: str
    seed: int
    params: dict[str, str]
    deep_link: str
    backend: Literal["mock", "adb"]
    mounted_at_ms: int
