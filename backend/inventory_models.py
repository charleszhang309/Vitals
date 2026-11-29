"""Wire types shared by the inventory endpoints and Agent heartbeat."""

from typing import Annotated, Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, StrictBool, StringConstraints, model_validator

AppID = Annotated[str, StringConstraints(pattern=r"^[a-z0-9]{8,64}$")]
PeripheralID = Annotated[str, StringConstraints(pattern=r"^[a-z0-9_-]{1,48}$")]
Name = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]
Percent = Annotated[int, Field(strict=True, ge=0, le=100)]
MAX_ICON = 64 * 1024
MAX_APPS = 500


class InventoryModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class AppsSyncCommand(InventoryModel):
    action: Literal["apps_sync"] = "apps_sync"
    payload: InventoryModel = Field(default_factory=InventoryModel)


class AppLaunchPayload(InventoryModel):
    app_id: AppID


class AppLaunchCommand(InventoryModel):
    action: Literal["app_launch"] = "app_launch"
    payload: AppLaunchPayload


class App(InventoryModel):
    id: AppID
    name: Name
    running: StrictBool


class Apps(InventoryModel):
    apps: list[App] = Field(max_length=MAX_APPS)
    refreshed_at: AwareDatetime


class AppsUpload(InventoryModel):
    apps: list[App] = Field(max_length=MAX_APPS)
    icons: dict[AppID, Annotated[str, StringConstraints(max_length=4*((MAX_ICON+2)//3))]] = Field(
        default_factory=dict, max_length=MAX_APPS,
    )

    @model_validator(mode="after")
    def validate_ids(self):
        ids = {app.id for app in self.apps}
        if len(ids) != len(self.apps) or self.icons.keys() - ids:
            raise ValueError("应用列表包含重复或无效的标识")
        return self


class BatteryPart(InventoryModel):
    battery: Percent | None
    charging: StrictBool | None


class Peripheral(BatteryPart):
    id: PeripheralID
    name: Name
    kind: Literal["mouse", "keyboard", "headset", "earbuds", "controller", "other"]
    parts: dict[Literal["left", "right", "case"], BatteryPart] | None
    source: Literal["bluetooth", "logitech", "razer", "rog", "apple"]
    updated_at: AwareDatetime


class Peripherals(InventoryModel):
    devices: list[Peripheral] = Field(max_length=16)
    updated_at: AwareDatetime
