"""只从软件菜单显式启用受信的外部通道驱动。"""

from __future__ import annotations

import math
import os
import sys
from hashlib import sha256
from pathlib import Path
from tempfile import NamedTemporaryFile
from threading import RLock
from types import ModuleType

from .base import _LOADING_PLUGIN, _register_drivers
from .plugin_api import DRIVER_API_VERSION, ChannelDriver, DriverError, OptionField

PLUGIN_DIRECTORY = "driver-plugins"
_PLUGIN_INSTALL_LOCK = RLock()


def _validate_metadata(cls: type[ChannelDriver], module: ModuleType) -> None:
    if not isinstance(cls, type) or not issubclass(cls, ChannelDriver) or cls.__module__ != module.__name__:
        raise ValueError("DRIVERS 必须声明本文件中定义的 ChannelDriver 子类")
    links = cls.link_types
    if (
        not isinstance(links, tuple)
        or not links
        or any(not isinstance(link, str) or not link.strip() for link in links)
        or len(set(links)) != len(links)
        or not isinstance(cls.description, str)
        or not isinstance(cls.multi_device, bool)
    ):
        raise ValueError(f"{cls.__name__} 的驱动描述或链路类型无效")
    if not isinstance(cls.point_area_hint(), str) or any(
        not isinstance(area, (tuple, list))
        or len(area) != 2
        or any(not isinstance(part, str) for part in area)
        for area in cls.point_areas()
    ):
        raise ValueError(f"{cls.__name__} 的点位区声明无效")
    for link in links:
        seen = set()
        for field in cls.option_schema(link):
            if (
                not isinstance(field, OptionField)
                or not isinstance(field.key, str)
                or not field.key.strip()
                or field.key in seen
                or field.type not in ("str", "port", "int", "float", "bool", "choice")
                or not isinstance(field.label, str)
                or not isinstance(field.hint, str)
                or any(not isinstance(label, str) for label in field.choice_labels)
            ):
                raise ValueError(f"{cls.__name__} 的链路 '{link}' 参数定义无效")
            if field.type in ("int", "float"):
                low = -1_000_000 if field.minimum is None else field.minimum
                high = 1_000_000 if field.maximum is None else field.maximum
                if not (
                    type(field.default) in (int, float)
                    and math.isfinite(field.default)
                    and -2_147_483_648 <= low <= field.default <= high <= 2_147_483_647
                    and (field.type == "float" or type(field.default) is int)
                ):
                    raise ValueError(f"参数 '{field.key}' 的默认值或数值范围无效")
            seen.add(field.key)


def _install_source(directory: Path, path: Path, source: bytes, digest: str) -> None:
    if path.parent == directory.resolve():
        return
    directory.mkdir(parents=True, exist_ok=True)
    target = directory / f"{path.stem[:80]}-{digest[:12]}.py"
    with NamedTemporaryFile(dir=directory, suffix=".tmp", delete=False) as handle:
        temp = Path(handle.name)
        try:
            handle.write(source)
            handle.close()
            os.replace(temp, target)
        finally:
            temp.unlink(missing_ok=True)


def install_driver_plugin(path: Path, directory: Path) -> tuple[str, ...]:
    """运行已由操作者确认的单文件插件，成功后安装到本机并注册整组驱动。"""
    try:
        path = path.resolve(strict=True)
        if path.suffix.lower() != ".py" or not path.is_file():
            raise ValueError("请选择单个 .py 驱动文件")
        source = path.read_bytes()
        digest = sha256(source).hexdigest()
        name = f"_vvphmi_driver_{digest}"
        # 同一文件可以从菜单重复选择，但不能覆盖一次成功注册时的模块。
        module = ModuleType(name)
        module.__file__ = str(path)
        with _PLUGIN_INSTALL_LOCK:
            if name in sys.modules:
                raise ValueError("此驱动文件已启用")
            sys.modules[name] = module
            try:
                token = _LOADING_PLUGIN.set(True)
                try:
                    exec(compile(source, str(path), "exec"), module.__dict__)  # noqa: S102 — 操作者已确认信任
                    version = getattr(module, "VVPHMI_DRIVER_API", None)
                    if type(version) is not int or version != DRIVER_API_VERSION:
                        raise ValueError(f"插件接口版本为 {version!r}，本程序需要 {DRIVER_API_VERSION}")
                    classes = getattr(module, "DRIVERS", None)
                    if not isinstance(classes, (tuple, list)) or not classes:
                        raise ValueError("插件必须通过 DRIVERS 声明至少一个驱动")
                    for cls in classes:
                        _validate_metadata(cls, module)
                finally:
                    _LOADING_PLUGIN.reset(token)
                return _register_drivers(classes, lambda: _install_source(directory, path, source, digest))
            except BaseException:
                sys.modules.pop(name, None)
                raise
    except (Exception, SystemExit) as exc:
        raise DriverError(f"{path.name} 启用失败：{exc}") from exc
