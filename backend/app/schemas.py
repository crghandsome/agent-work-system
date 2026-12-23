"""Pydantic API 模型。"""
from __future__ import annotations

from pydantic import BaseModel, Field, field_validator, model_validator


# ── Skill ──
class SkillCreate(BaseModel):
    name: str = Field(..., description="Skill 名称，与 Anthropic 规范一致：小写字母/数字/连字符")
    description: str = Field(..., description="用途描述（frontmatter.description）")
    instructions: str = Field(..., description="Skill 指令正文（SKILL.md body）")
    source: str = Field("template", description="agent_dialog|template|zip")


class SkillOut(BaseModel):
    id: str
    name: str
    description: str
    instructions: str
    status: str
    source: str

    model_config = {"from_attributes": True}


# ── Plugin ──
class PluginOut(BaseModel):
    id: str
    key: str
    name: str
    description: str = ""
    mechanism: str = ""
    extension_point: str
    slot_semantics: str
    config_schema: dict = {}
    config: dict = {}
    builtin: bool
    enabled: bool
    source: str = "builtin"
    source_url: str = ""
    version: str = "1.0.0"
    author: str = ""
    user_editable: bool = False
    install_path: str = ""

    from pydantic import field_validator

    @field_validator("config_schema", "config", mode="before")
    @classmethod
    def _dict(cls, v): return v if isinstance(v, dict) else {}

    model_config = {"from_attributes": True}


# ── Agent ──
class AgentCreate(BaseModel):
    name: str
    description: str = ""
    system_prompt: str = ""
    model: str = ""
    skill_keys: list[str] = Field(default_factory=list)
    tool_keys: list[str] = Field(default_factory=list, description="显式挂载的本地工具名称列表")
    plugins: list[str] = Field(default_factory=list, description="挂载的插件 key 列表（纯 DSH 无槽位模式）")
    plugin_keys: dict[str, str] | list[str] = Field(default_factory=dict, description="兼容字段；传入列表或字典均可")
    plugin_config: dict = Field(default_factory=dict)

    @field_validator("plugin_keys", mode="before")
    @classmethod
    def _norm_pk_in(cls, v):
        if isinstance(v, list):
            return {str(k): str(k) for k in v if k}
        return v if isinstance(v, dict) else {}

    @model_validator(mode="after")
    def _sync_plugins_in(self):
        if self.plugins and not self.plugin_keys:
            self.plugin_keys = {str(k): str(k) for k in self.plugins if k}
        return self


class AgentOut(BaseModel):
    id: str
    name: str
    version: int
    description: str
    system_prompt: str
    model: str
    skill_keys: list
    tool_keys: list[str] = Field(default_factory=list)
    plugins: list[str] = Field(default_factory=list)
    plugin_keys: dict
    plugin_config: dict
    status: str

    @field_validator("plugin_keys", mode="before")
    @classmethod
    def _norm_pk_out(cls, v):
        if isinstance(v, list):
            return {str(k): str(k) for k in v if k}
        return v if isinstance(v, dict) else {}

    @model_validator(mode="after")
    def _fill_plugins_out(self):
        if not self.plugins and isinstance(self.plugin_keys, dict):
            self.plugins = list(dict.fromkeys(str(v) for v in self.plugin_keys.values() if v))
        return self

    model_config = {"from_attributes": True}


# ── Run ──
class RunCreate(BaseModel):
    input: str
    use_rag: bool = True
    history: list[dict] = Field(default_factory=list)  # 多轮对话历史 [{role, content}]
    model: str = ""  # 可选：覆盖 Agent 默认模型（Playground 切换模型用）
    session_id: str = ""  # 可选：Playground/调用方会话ID，用于短期记忆隔离


class RunOut(BaseModel):
    id: str
    agent_id: str
    status: str
    input_text: str
    output_text: str
    error: str
    steps: list
    token_usage: dict

    model_config = {"from_attributes": True}


# ── RAG ──
class DocumentCreate(BaseModel):
    title: str = ""
    content: str


class SearchHit(BaseModel):
    text: str
    score: float
    document_id: str
    title: str


class SearchOut(BaseModel):
    query: str
    hits: list[SearchHit]
    reranked: bool
