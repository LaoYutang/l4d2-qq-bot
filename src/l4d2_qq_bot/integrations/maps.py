"""Look up local mission names before falling back to the cached map API."""

import json
import logging
import re
from pathlib import Path
from urllib.parse import quote

from .cache import AsyncTTLCache
from .http import ExternalAPIError, ExternalHTTP

logger = logging.getLogger(__name__)


def load_mission_names(config_path: Path) -> dict[str, str]:
    path = config_path.parent / "mission.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        return {}
    except json.JSONDecodeError as exc:
        logger.warning("%s 第 %d 行第 %d 列 JSON 格式错误，已忽略", path, exc.lineno, exc.colno)
        return {}
    except (OSError, ValueError, RecursionError) as exc:
        logger.warning("无法读取 %s，已忽略（%s）", path, type(exc).__name__)
        return {}
    if not isinstance(data, dict):
        logger.warning("%s 顶层应为地图代码到名称的 JSON 对象，已忽略", path)
        return {}

    names = {
        code: name.strip()
        for code, name in data.items()
        if code.strip() and isinstance(name, str) and name.strip()
    }
    if len(names) != len(data):
        logger.warning(
            "%s 已跳过 %d 条无效映射，地图代码和名称都应为非空字符串",
            path,
            len(data) - len(names),
        )
    logger.info("已从 %s 加载 %d 条地图名称映射", path, len(names))
    return names


class MapNameClient:
    def __init__(
        self, http: ExternalHTTP, base_url: str = "", *, local_names: dict[str, str] | None = None
    ):
        self.http = http
        self.base_url = base_url.rstrip("/")
        self._local_names = local_names or {}
        self._cache: AsyncTTLCache[str] = AsyncTTLCache(3600, 512)

    async def name(self, code: str) -> str:
        if local_name := self._local_names.get(code):
            return local_name
        if not self.base_url or not re.fullmatch(r"[\w.-]{1,128}", code) or code in {".", ".."}:
            return code
        try:
            return await self._cache.get(code, lambda: self._fetch(code))
        except ExternalAPIError as exc:
            logger.info("地图名称接口不可用，保留地图代码：%s", exc.reason)
            return code

    async def _fetch(self, code: str) -> str:
        raw = await self.http.read(
            "GET",
            f"{self.base_url}/{quote(code, safe='')}",
            max_bytes=4096,
            timeout_seconds=2.0,
        )
        try:
            result = raw.decode("utf-8-sig").strip()
        except UnicodeDecodeError:
            raise ExternalAPIError("地图名称编码错误") from None
        if not result or len(result) > 200 or result.startswith("<"):
            raise ExternalAPIError("地图名称格式错误")
        if result.startswith(("{", "[")):
            try:
                structured = json.loads(result)
            except ValueError:
                structured = None
            if isinstance(structured, (dict, list)):
                raise ExternalAPIError("地图名称接口应返回纯文本")
        return result

    async def close(self) -> None:
        await self._cache.close()
