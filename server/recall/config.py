"""Configuration models and TOML store for Semantic Recall (data/config/recall.toml)."""
from pydantic import BaseModel, ConfigDict, Field, StrictBool, field_validator, model_validator
from ..tomlstore import TomlFile


class ApiConfig(BaseModel):
    model_config = ConfigDict(extra='ignore')
    url: str = ''
    api_key: str = ''
    model: str = 'qwen3-vl-embedding'
    dimensions: int = Field(default=512, ge=0, le=8192)
    timeout: float = Field(default=8.0, ge=1.0, le=120.0, allow_inf_nan=False)
    batch: int = Field(default=16, ge=1, le=256)

    @field_validator('url')
    @classmethod
    def valid_url(cls, value):
        value = (value or '').strip().rstrip('/')
        if value and not value.startswith(('http://', 'https://')):
            raise ValueError('Embedding API URL must start with http:// or https://')
        return value

    @field_validator('model', 'api_key')
    @classmethod
    def trimmed(cls, value):
        return (value or '').strip()


class RetrievalConfig(BaseModel):
    model_config = ConfigDict(extra='ignore')
    top_k: int = Field(default=5, ge=1, le=50)
    min_score: float = Field(default=0.45, ge=-1.0, le=1.0, allow_inf_nan=False)
    max_chars: int = Field(default=3000, ge=200, le=50000)
    min_query_chars: int = Field(default=4, ge=0, le=1000)
    dedupe_session: StrictBool = True


class ChunkConfig(BaseModel):
    model_config = ConfigDict(extra='ignore')
    size: int = Field(default=600, ge=100, le=8000)
    overlap: int = Field(default=80, ge=0, le=2000)

    @model_validator(mode='after')
    def valid_overlap(self):
        if self.overlap >= self.size:
            raise ValueError('chunk.overlap must be smaller than chunk.size')
        return self


class RecallConfig(BaseModel):
    model_config = ConfigDict(extra='ignore')
    api: ApiConfig = Field(default_factory=ApiConfig)
    retrieval: RetrievalConfig = Field(default_factory=RetrievalConfig)
    chunk: ChunkConfig = Field(default_factory=ChunkConfig)


class ModuleRecallConfig(BaseModel):
    """Per-module [recall] section in agents.toml and chat.toml."""
    model_config = ConfigDict(extra='ignore')
    enabled: StrictBool = False
    top_k: int | None = Field(default=None, ge=1, le=50)
    min_score: float | None = Field(default=None, ge=-1.0, le=1.0, allow_inf_nan=False)
    max_chars: int | None = Field(default=None, ge=200, le=50000)

    @field_validator('top_k', 'min_score', 'max_chars', mode='before')
    @classmethod
    def empty_as_none(cls, value):
        if value == '' or value is None:
            return None
        return value


TEMPLATE = '''# Semantic recall (vector memory) shared by Agents (workspace memory) and Chat (assistant memory).
[api]
url = ""
api_key = ""
model = "qwen3-vl-embedding"
dimensions = 512
timeout = 8
batch = 16

[retrieval]
top_k = 5
min_score = 0.45
max_chars = 3000
min_query_chars = 4
dedupe_session = true

[chunk]
size = 600
overlap = 80
'''


def config_file(core):
    config = TomlFile(core.paths.config_dir / 'recall.toml', RecallConfig, TEMPLATE)
    core.modules.setdefault('raw_configs', {})['recall'] = config
    return config
