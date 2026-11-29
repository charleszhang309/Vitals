"""Wire models shared by native-control endpoints, Deck and the agent channel."""

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator


class ControlModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


DisplayId = Annotated[str, Field(pattern=r"^[a-zA-Z0-9_-]{1,64}$")]
AppName = Annotated[str, Field(min_length=5, max_length=255, pattern=r'^[^/\\<>:"|?*\x00-\x1fA-Z]+\.exe$')]
CUSTOM_FOLDER_ID = r"[a-z0-9][a-z0-9_-]{0,47}"
FolderId = Annotated[str, Field(pattern=rf"^(desktop|downloads|documents|pictures|music|videos|home|custom:{CUSTOM_FOLDER_ID})$")]
Percent = Annotated[int, Field(ge=0, le=100)]


class Display(ControlModel):
    id: DisplayId
    name: str = Field(min_length=1, max_length=128)
    kind: Literal["internal", "external"]
    percent: Percent


class DisplayList(ControlModel):
    displays: list[Display] = Field(max_length=32)


class SetBrightness(ControlModel):
    display: DisplayId
    percent: Percent


class Brightness(ControlModel):
    display: DisplayId
    mode: Literal["step", "set"]
    value: int = Field(ge=-100, le=100)

    @model_validator(mode="after")
    def absolute_percent(self):
        if self.mode == "set" and self.value < 0:
            raise ValueError("亮度百分比必须为 0 到 100")
        return self


class Appearance(ControlModel):
    mode: Literal["toggle", "light", "dark"]


class Dnd(ControlModel):
    mode: Literal["toggle", "on", "off"]


class WindowTopmost(ControlModel):
    mode: Literal["toggle"]


class OpenFolder(ControlModel):
    folder: FolderId


class AudioSession(ControlModel):
    app: AppName
    name: str = Field(min_length=1, max_length=256)
    percent: Percent
    muted: bool
    active: bool


class Sessions(ControlModel):
    sessions: list[AudioSession]


class SessionChange(ControlModel):
    percent: Percent | None = None
    muted: bool | None = None

    @model_validator(mode="after")
    def require_change(self):
        if self.percent is None and self.muted is None:
            raise ValueError("至少设置音量或静音状态")
        return self


class AppMute(ControlModel):
    app: AppName


class AppVolume(AppMute):
    step: int = Field(ge=-100, le=100)


class ReadBrightnessCommand(ControlModel):
    action: Literal["brightness_get"] = "brightness_get"
    payload: ControlModel = Field(default_factory=ControlModel)


class BrightnessCommand(ControlModel):
    action: Literal["brightness"] = "brightness"
    payload: Brightness


class AppearanceCommand(ControlModel):
    action: Literal["appearance"] = "appearance"
    payload: Appearance


class DndCommand(ControlModel):
    action: Literal["dnd"] = "dnd"
    payload: Dnd


class FolderCommand(ControlModel):
    action: Literal["open_folder"] = "open_folder"
    payload: OpenFolder
