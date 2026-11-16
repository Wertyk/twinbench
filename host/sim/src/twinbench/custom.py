"""Load explicitly selected local Python models at the shell boundary."""

import hashlib
import importlib
import importlib.machinery
import re
import sys
from dataclasses import fields
from pathlib import Path
from types import ModuleType

from twinbench_core.models import CustomI2c


def resolve_custom(row: dict, path: str, directory: Path) -> dict:
    if row.get("kind") != "custom" or isinstance(row.get("model"), CustomI2c):
        return row
    reference = row.get("model")
    if (
        not isinstance(reference, str)
        or re.fullmatch(r"[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*:[A-Za-z_]\w*", reference) is None
    ):
        raise ValueError(f"{path}.model: expected module:Class")
    if set(row) - {"name", "kind", "model", "params", "bus", "address"}:
        raise ValueError(f"{path}: unknown custom device fields")
    for key, high in (("bus", 255), ("address", 127)):
        if type(row.get(key)) is not int or not 0 <= row[key] <= high:
            raise ValueError(f"{path}.{key}: expected an integer in [0, {high}]")
    params = row.get("params", {})
    if not isinstance(params, dict):
        raise ValueError(f"{path}.params: expected a table")
    module, name = reference.split(":")
    try:
        # A private namespace avoids sys.modules collisions between bench directories.
        root = str(directory.resolve())
        local = importlib.machinery.PathFinder.find_spec(module.split(".")[0], [root])
        if local is not None:
            prefix = "_twinbench_custom_" + hashlib.sha256(root.encode()).hexdigest()[:16]
            if prefix not in sys.modules:
                package = ModuleType(prefix)
                package.__path__ = [root]
                sys.modules[prefix] = package
            saved = sys.path[:]
            try:
                sys.path.insert(0, root)
                loaded = importlib.import_module(f"{prefix}.{module}")
            finally:
                sys.path[:] = saved
        else:
            loaded = importlib.import_module(module)
        cls = getattr(loaded, name)
        if not isinstance(cls, type) or not issubclass(cls, CustomI2c):
            raise ValueError("expected a CustomI2c class")
    except Exception as error:
        raise ValueError(f"{path}.model: {reference}: {type(error).__name__}: {error}") from error
    allowed = {field.name for field in fields(cls) if field.init} - {"bus", "address"}
    for key in params:
        if key not in allowed:
            raise ValueError(f"{path}.params.{key}: unknown configuration field")
    try:
        model = cls(bus=row["bus"], address=row["address"], **params)
        model.validate()
    except Exception as error:
        field = next((key for key in params if str(error).startswith(f"{key}:")), None)
        location = f"{path}.params.{field}" if field else f"{path}.params"
        raise ValueError(f"{location}: {reference}: {type(error).__name__}: {error}") from error
    return {key: value for key, value in row.items() if key != "params"} | {"model": model}


def resolve_devices(data: dict, directory: Path) -> dict:
    rows = data.get("devices")
    if not isinstance(rows, list):
        return data
    return data | {
        "devices": [
            resolve_custom(row, f"devices[{i}]", directory) if isinstance(row, dict) else row
            for i, row in enumerate(rows)
        ]
    }
