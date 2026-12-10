import os
import re
from pathlib import Path
from typing import Literal
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ConfigDict, Field, model_validator

ROOT = Path(__file__).resolve().parent.parent


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ModelProfile(StrictModel):
    id: str = Field(pattern=r"^[a-zA-Z0-9_-]{1,64}$")
    protocol: Literal["openai", "anthropic", "gemini"] = "openai"
    role: Literal["any", "plan", "assess", "review"] = "any"
    endpoint: str
    model: str = Field(min_length=1, max_length=150)
    key_env: str = Field(pattern=r"^[A-Z][A-Z0-9_]{0,99}$")
    model_env: str | None = Field(default=None, pattern=r"^[A-Z][A-Z0-9_]{0,99}$")
    max_output_tokens: int = Field(default=3000, ge=300, le=8000)
    api_version: str = "2023-06-01"
    token_parameter: Literal["max_completion_tokens", "max_tokens"] = "max_completion_tokens"
    thinking_level: Literal["minimal", "low", "medium", "high"] | None = None


class SourceProfile(StrictModel):
    id: str = Field(pattern=r"^[a-zA-Z0-9_-]{1,64}$")
    kind: Literal["rss", "json", "tavily", "tavily_links", "telegram_api", "gemini_search", "public_index", "telegram_public", "platform_orders", "uk_ocds"]
    url: str = ""
    key_env: str | None = Field(default=None, pattern=r"^[A-Z][A-Z0-9_]{0,99}$")
    queries: list[str] = Field(default_factory=list, max_length=100)
    queries_per_run: int | None = Field(default=None, ge=1, le=30)
    rotation_offset: int = Field(default=0, ge=0, le=10000)
    domains: list[str] = Field(default_factory=list, max_length=100)
    # Search engines may estimate dates. Explicit opt-in, unlike source feeds.
    accept_search_dates: bool = False
    search_model: str = Field(default="gemini-3.5-flash-lite", pattern=r"^[A-Za-z0-9._-]{1,150}$")
    link_paths: list[str] = Field(default_factory=list, max_length=20)
    max_pages: int = Field(default=12, ge=1, le=30)
    search_time_range: Literal['day', 'week', 'month', 'year'] | None = 'day'
    include_terms: list[str] = Field(default_factory=list,max_length=40)
    adapter: Literal['bee'] | None = None

    @model_validator(mode="after")
    def valid_domains(self):
        self.domains = [value.strip().lower().encode("idna").decode("ascii") for value in self.domains]
        for value in self.domains:
            labels = value.split(".")
            if len(value) > 253 or len(labels) < 2 or labels[-1].isdigit() or any(
                not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label) for label in labels
            ):
                raise ValueError("Use explicit hostnames without schemes, paths, IPs or wildcards")
        return self


class LeadConfig(StrictModel):
    enabled: bool = False
    timezone: str = "Asia/Dhaka"
    freshness: Literal["24h", "today"] = "24h"
    group_id_env: str = "LEADS_TELEGRAM_CHAT_ID"
    models: list[ModelProfile] = Field(default_factory=list, max_length=1000)
    sources: list[SourceProfile] = Field(default_factory=list, max_length=1000)
    telegram_source_chat_ids: list[int] = Field(default_factory=list, max_length=1000)
    concurrency: int = Field(default=4, ge=1, le=32)
    max_jobs_per_tick: int = Field(default=40, ge=1, le=1000)
    max_jobs_per_run: int = Field(default=1000, ge=1, le=10000)
    max_results_per_source: int = Field(default=30, ge=1, le=200)
    max_candidates_per_run: int = Field(default=500, ge=1, le=10000)
    min_confidence: float = Field(default=0.8, ge=0, le=1)
    generate_queries: bool = True
    max_queries_per_source: int = Field(default=8, ge=1, le=30)
    require_review: bool = False
    send_run_reports: bool = False
    send_empty_run_reports: bool = True
    discover_public_channels: bool = False
    max_discovered_sources: int = Field(default=20, ge=1, le=100)
    max_web_queries_per_run: int = Field(default=40, ge=1, le=100)

    @model_validator(mode="after")
    def valid(self):
        ZoneInfo(self.timezone)
        if not re.fullmatch(r"[A-Z][A-Z0-9_]{0,99}", self.group_id_env):
            raise ValueError("Invalid chat environment variable name")
        for profiles in (self.models, self.sources):
            if len({p.id for p in profiles}) != len(profiles):
                raise ValueError("Profile IDs must be unique")
        for source in self.sources:
            if source.kind in {"tavily", "tavily_links", "telegram_api", "gemini_search"}:
                if not source.key_env or (not self.generate_queries and not source.queries) or any(not 1 <= len(q) <= 400 for q in source.queries):
                    raise ValueError("Tavily requires key_env and bounded search queries")
            elif not source.url:
                raise ValueError("Feed URL required")
            if source.kind=='platform_orders' and (source.adapter!='bee' or source.url!='https://bee-online.ru/orders'):
                raise ValueError('Unsupported public platform endpoint')
            if source.kind=='uk_ocds' and source.url!='https://www.find-tender.service.gov.uk/api/1.0/ocdsReleasePackages':
                raise ValueError('Use the official Find a Tender endpoint')
            if any(not 1<=len(t)<=100 for t in source.include_terms):
                raise ValueError('Invalid feed keyword')
        if sum(min(len(s.queries),s.queries_per_run or len(s.queries)) for s in self.sources
               if s.kind=='tavily_links') > self.max_web_queries_per_run:
            raise ValueError('Web query budget exceeded')
        if self.enabled and (not self.models or not (self.sources or self.telegram_source_chat_ids)):
            raise ValueError("Enabled search requires models and sources")
        if self.enabled:
            if any(source.accept_search_dates for source in self.sources):
                raise ValueError("Zaruka requires verified original dates, not search date estimates")
            for role in (["assess", "review"] if self.require_review else ["assess"]):
                if not any(profile.role in {role, "any"} for profile in self.models):
                    raise ValueError("Missing model role: " + role)
            if self.generate_queries and any(s.kind == "tavily" for s in self.sources) and not any(p.role in {"plan", "any"} for p in self.models):
                raise ValueError("Missing planner role")
        return self


def load():
    config = LeadConfig.model_validate_json((ROOT / "config/leads.json").read_text(encoding="utf-8-sig"))
    criteria = (ROOT / "ТРЕБОВАНИЯ_К_ЗАКАЗАМ.txt").read_text(encoding="utf-8-sig").strip()
    if len(criteria) > 100000 or (config.enabled and len(criteria) < 30):
        raise ValueError("Search requirements must contain 30-100000 characters")
    return config, criteria


def destination(config):
    value = os.environ.get(config.group_id_env, "")
    if not re.fullmatch(r"-[1-9][0-9]{0,18}", value):
        raise ValueError("Set a negative numeric Telegram group ID")
    return int(value)
