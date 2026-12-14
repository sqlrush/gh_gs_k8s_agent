"""管控 API 登记仓库:按名字查 scripts/registry/api/ 下的登记(见 api_entry.py)。与 registry.Registry 并列,互不混装。"""
from __future__ import annotations

import pathlib
from typing import Dict, List, Optional

from .api_entry import ApiEntry, load_api
from .registry import RegistryError, api_yaml_paths, default_dir


class ApiRegistry:
    """一个登记目录里的全部管控 API。首次访问时加载,之后进程内缓存。"""

    def __init__(self, root: Optional[pathlib.Path] = None):
        self._root = pathlib.Path(root) if root is not None else default_dir()
        self._by_name: Optional[Dict[str, ApiEntry]] = None

    @property
    def root(self) -> pathlib.Path:
        return self._root

    def _load(self) -> Dict[str, ApiEntry]:
        if self._by_name is not None:
            return self._by_name
        loaded: Dict[str, ApiEntry] = {}
        for path in api_yaml_paths(self._root):
            entry = load_api(path)
            if entry.name in loaded:
                raise RegistryError("管控 API %s 重复登记(%s)" % (entry.name, path))
            loaded[entry.name] = entry
        self._by_name = loaded
        return loaded

    def names(self) -> List[str]:
        return sorted(self._load())

    def entries(self) -> List[ApiEntry]:
        return [self._load()[n] for n in self.names()]

    def find(self, name: str) -> ApiEntry:
        loaded = self._load()
        if name not in loaded:
            raise RegistryError("未登记管控 API %s" % name)
        return loaded[name]
