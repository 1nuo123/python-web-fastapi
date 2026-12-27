"""应用配置原始映射基础设施模块。"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import TypeAlias

SettingsPrimitive: TypeAlias = str | int | float | bool | None
SettingsTreeValue: TypeAlias = (
    SettingsPrimitive
    | Sequence["SettingsTreeValue"]
    | Mapping[str, "SettingsTreeValue"]
)
SettingsTreeMapping: TypeAlias = Mapping[str, SettingsTreeValue]
RawSettingsMapping: TypeAlias = SettingsTreeMapping
SettingsOverrideMapping: TypeAlias = SettingsTreeMapping
RawTomlContent: TypeAlias = SettingsTreeMapping
