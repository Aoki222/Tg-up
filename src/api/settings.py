"""上传配置 API 的请求体。只覆盖 upload.toml，不碰 .env。"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field, field_validator, model_validator

from ..domain.engine_tuning import default_engine_tuning


class ChatAliasPayload(BaseModel):
    chat_id: int
    alias: str = ""
    title: str = ""

    @field_validator("chat_id")
    @classmethod
    def chat_id_nonzero(cls, value: int) -> int:
        if value == 0:
            raise ValueError("chat_id 不能为 0")
        return value


class FolderRoutePayload(BaseModel):
    path: str
    chat_id: int = 0
    name: str = ""
    topic_enabled: bool | None = None
    enabled: bool = True
    platform: Literal["telegram", "gdrive"] = "telegram"
    dest_id: str = ""
    caption_template: str | None = None
    preview: Literal["off", "first_frame", "grid"] | None = None
    grid_layout: str | None = None
    topic_mode: Literal["off", "auto", "fixed"] | None = None
    topic_id: int | None = None
    settle_delay_seconds: int = Field(default=0, ge=0, le=86400)

    @field_validator("path")
    @classmethod
    def path_not_empty(cls, value: str) -> str:
        text = value.strip()
        if not text:
            raise ValueError("路由路径不能为空")
        return text

    @field_validator("dest_id")
    @classmethod
    def dest_strip(cls, value: str) -> str:
        return value.strip()

    @field_validator("caption_template")
    @classmethod
    def caption_limit(cls, value: str | None) -> str | None:
        if value is not None and len(value) > 2000:
            raise ValueError("说明模板最长 2000 字")
        return value

    @model_validator(mode="after")
    def fill_destination(self):
        if self.platform == "telegram" and not self.dest_id and self.chat_id:
            self.dest_id = str(self.chat_id)
        if not self.dest_id:
            raise ValueError("路由需要目标")
        if self.platform == "telegram" and not self.chat_id and self.dest_id.lstrip("-").isdigit():
            self.chat_id = int(self.dest_id)
        return self


class DriveFolderPayload(BaseModel):
    folder_id: str
    name: str = ""

    @field_validator("folder_id")
    @classmethod
    def folder_not_empty(cls, value: str) -> str:
        text = value.strip()
        if not text:
            raise ValueError("folder id 不能为空")
        return text


class ObserverRootPayload(BaseModel):
    path: str
    enabled: bool = True

    @field_validator("path")
    @classmethod
    def root_path_not_empty(cls, value: str) -> str:
        text = value.strip()
        if not text:
            raise ValueError("根路径不能为空")
        return text


class SettingsPayload(BaseModel):
    revision: int | None = None
    schedule_order: Literal["oldest", "natural", "created", "smallest"] = "oldest"
    chat_id: int
    watch_enabled: bool = True
    observer_roots: list[ObserverRootPayload] = Field(default_factory=list)
    observer_paths: list[str] = Field(default_factory=list)
    observer_path: str | None = None
    page_dir: str = "page"
    archive_dir: str = "uploaded"
    preview: Literal["off", "first_frame", "grid"] = "off"
    grid_layout: str = "3x5"
    grid_timestamp: bool = True
    grid_metadata: bool = True
    caption_template: str = ""
    topic_creation_enabled: bool = True

    @field_validator("caption_template")
    @classmethod
    def global_caption_limit(cls, value: str) -> str:
        if len(value) > 2000:
            raise ValueError("说明模板最长 2000 字")
        return value
    after_success: Literal["keep", "delete", "move_to_archive"] = "keep"
    auto_slice: bool = False
    # 账号级上传并发固定为 1，文件内部并发由 FastTelethon 负责。
    concurrency: int = Field(default=1, ge=1, le=32)
    max_retries: int = Field(default=3, ge=1, le=20)
    upload_timeout_seconds: int = Field(default=1200, ge=30)
    assigned_timeout_seconds: int = Field(default=600, ge=30)
    stable_timeout_seconds: float = Field(default=1800, ge=1)
    bot_duty_enabled: bool = False
    bot_duty_active: int = Field(default=3, ge=1, le=64)
    bot_duty_shift_seconds: int = Field(default=480, ge=0, le=86400)
    bot_duty_rest_seconds: int = Field(default=480, ge=0, le=86400)
    engine: dict[str, Any] = Field(default_factory=default_engine_tuning)
    watch_extensions: list[str] | None = None
    video_extensions: list[str] | None = None
    routes: list[FolderRoutePayload] = Field(default_factory=list)
    chats: list[ChatAliasPayload] = Field(default_factory=list)
    drive_folders: list[DriveFolderPayload] = Field(default_factory=list)
