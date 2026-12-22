"""全球交易所休市日历数据源。

六组市场（对齐 iFinD 休市日历习惯）：中国内地 / 香港台湾 / 美国 / 亚太 /
欧洲中东 / 美洲，共 19 个市场 + 内地调休上班日。

数据策略：
  - 海外 19 市场：纯离线。快照烤入 holidays_data.py（由 gen_holidays_data.py
    从 exchange_calendars 预生成，含假日名与各交易所自己的周末定义），
    运行时零第三方依赖（httpx 除外），不要求 app 环境装 pandas。
  - 中国内地：在线刷新 holiday-cn（NateScarlet/holiday-cn，国务院公告
    结构化 JSON，含调休上班日）。三镜像轮换（fastly/gcore/testingcf，
    2026-12 实测可用）；某年 404 = 公告未发布属正常，静默跳过。
    全部失败时退回烤入快照，休市日历是低频数据、快照一年内足够准。

维护节奏：每年 11-12 月（国务院公告次年安排后）在 TT Calendar 根目录重跑
    python gen_holidays_data.py
即可把海外市场快照与内地兜底数据整体前滚一年（生成器须放 TT Calendar
根目录，放 plugins/ 会被加载器当插件扫描误报 pandas 缺失）。
"""

from __future__ import annotations

import asyncio
import json
import logging
from datetime import date as date_t, datetime
from pathlib import Path
from typing import Any

import httpx

from tt_calendar.models import Event, ImportResult
from tt_calendar.sources.base import LayerSpec, Source

# 插件是单文件加载（plugins 目录不在 sys.path），数据快照不能跨 .py import，
# 用同目录 JSON 承载（加载器只扫描 .py，不会把 JSON 当插件）。
_DATA_PATH = Path(__file__).resolve().parent / "holidays_data.json"
with open(_DATA_PATH, encoding="utf-8") as _f:
    _DATA: dict[str, Any] = json.load(_f)

CN_HOLIDAYS: dict[str, str] = _DATA["cn_holidays"]
CN_WORKDAYS: dict[str, str] = _DATA["cn_workdays"]
MARKET_META: list[dict[str, Any]] = _DATA["market_meta"]
MARKETS: dict[str, dict[str, Any]] = _DATA["markets"]

log = logging.getLogger(__name__)

_PREFIX = "holidays_"

_CN_LAYER = _PREFIX + "cn"        # 中国内地休市（沪深北三所节假日一致）
_CN_WORK_LAYER = _PREFIX + "cn_work"  # 内地调休上班日（周末开市）

# holiday-cn 镜像（2026-12 实测：三个 jsdelivr 节点可用，ghproxy 类全挂）
_MIRRORS: tuple[str, ...] = (
    "https://fastly.jsdelivr.net/gh/NateScarlet/holiday-cn@master/{}.json",
    "https://gcore.jsdelivr.net/gh/NateScarlet/holiday-cn@master/{}.json",
    "https://testingcf.jsdelivr.net/gh/NateScarlet/holiday-cn@master/{}.json",
)
_TIMEOUT_SECONDS = 15

# 市场中文名（事件标题用）
_MARKET_LABELS = {m["key"]: m["label"] for m in MARKET_META}


class HolidaysSource(Source):
    """全球交易所休市日历导入源。

    海外市场读烤入快照；中国内地优先在线刷新 holiday-cn（拿最新公告的
    年份 + 调休上班日），失败退回快照。一次 fetch 输出全部图层事件。
    """

    source_id: str = "holidays"
    display_name: str = "全球交易所休市日历"
    group: str = "休市日历"
    needs_internet: bool = True  # 内地在线刷新；离线时退回烤入快照
    needs_credentials: bool = False
    # 休市安排全年稳定：回看近 1 个月、前瞻 400 天（次年安排公告后一次覆盖全年）
    refresh_past_days: int = 30
    refresh_future_days: int = 400

    def __init__(self) -> None:
        super().__init__()
        self._client: httpx.AsyncClient | None = None

    async def _get_client(self) -> httpx.AsyncClient:
        if self._client is None or self._client.is_closed:
            self._client = httpx.AsyncClient(timeout=_TIMEOUT_SECONDS)
        return self._client

    async def close(self) -> None:
        if self._client and not self._client.is_closed:
            await self._client.aclose()
        self._client = None

    # ------------------------------------------------------------------
    # 图层声明
    # ------------------------------------------------------------------

    def layer_specs(self) -> list[LayerSpec]:
        specs = [LayerSpec(
            layer_id=_CN_LAYER,
            display_name="休市日历·中国内地",
            enabled=True,
            color="#C62828",
            sort_order=20,
            kind="dot",
            group=self.group,
            config={"market": "cn"},
        )]
        # 内地调休上班日独立图层：周末显示「要上班的日子」，可单独开关
        specs.append(LayerSpec(
            layer_id=_CN_WORK_LAYER,
            display_name="调休上班日·中国内地",
            enabled=True,
            color="#2E7D32",
            sort_order=21,
            kind="dot",
            group=self.group,
            config={"market": "cn_work"},
        ))
        specs.extend(
            LayerSpec(
                layer_id=_PREFIX + m["key"],
                display_name=f"休市日历·{m['label']}",
                enabled=bool(m["enabled"]),
                color=str(m["color"]),
                sort_order=22,
                kind="dot",
                group=self.group,
                config={"market": m["key"]},
            )
            for m in MARKET_META
        )
        return specs

    def field_specs(self) -> dict[str, Any]:
        return {
            "meta": [{"key": "holiday", "label": "假日"}],
        }

    # ------------------------------------------------------------------
    # 在线刷新：中国内地（holiday-cn）
    # ------------------------------------------------------------------

    async def _fetch_holiday_cn(self, year: int) -> dict[str, Any] | None:
        """拉某年 holiday-cn JSON。返回 {holidays: {date: name}, workdays: {date: name}}
        或 None（404=公告未发布 / 镜像全失败）。"""
        client = await self._get_client()
        for tpl in _MIRRORS:
            url = tpl.format(year)
            try:
                resp = await client.get(url)
                if resp.status_code == 404:
                    return None  # 次年安排未公告，属正常状态
                if resp.status_code != 200:
                    continue
                data = resp.json()
                holidays: dict[str, str] = {}
                workdays: dict[str, str] = {}
                for item in data.get("days", []):
                    ds = str(item.get("date") or "")
                    name = str(item.get("name") or "").strip()
                    if not ds or not name:
                        continue
                    if item.get("isOffDay"):
                        holidays[ds] = name
                    else:
                        workdays[ds] = name
                if holidays or workdays:
                    return {"holidays": holidays, "workdays": workdays}
                return None
            except Exception:
                continue
        return None

    async def _refresh_cn(
        self, start: date_t, end: date_t
    ) -> tuple[dict[str, str], dict[str, str], list[str]]:
        """合并烤入快照与在线数据：在线成功的年份整年覆盖快照。

        返回 (holidays, workdays, warnings)。在线全失败不报错——退回快照
        本身就是这个源的降级设计。
        """
        holidays: dict[str, str] = dict(CN_HOLIDAYS)
        workdays: dict[str, str] = dict(CN_WORKDAYS)
        years = list(range(start.year, end.year + 1))
        warnings: list[str] = []

        # 串行请求（数据源无并发压力需求，镜像轮换天然串行）
        for y in years:
            data = await self._fetch_holiday_cn(y)
            if data is None:
                in_snapshot = any(k.startswith(f"{y}-") for k in CN_HOLIDAYS)
                # 只对「今年/明年」缺数据告警；更远的年份（如 400 天窗口跨进的次年之后）
                # 公告本来就还没发布，404 属正常，不该把整次刷新标成 error。
                near = datetime.now().year <= y <= datetime.now().year + 1
                if not in_snapshot and near:
                    warnings.append(f"{y} 年内地数据源不可用且快照未覆盖")
                continue
            for k in [k for k in holidays if k.startswith(f"{y}-")]:
                del holidays[k]
            for k in [k for k in workdays if k.startswith(f"{y}-")]:
                del workdays[k]
            holidays.update(data["holidays"])
            workdays.update(data["workdays"])

        return holidays, workdays, warnings

    # ------------------------------------------------------------------
    # fetch
    # ------------------------------------------------------------------

    async def fetch(
        self,
        start: date_t,
        end: date_t,
        **kwargs: Any,
    ) -> tuple[list[Event], ImportResult]:
        """拉取 [start, end]（含两端）的休市事件。"""
        all_events: list[Event] = []
        errors: list[str] = []

        # ---- 海外市场：烤入快照 ----
        for key, snap in MARKETS.items():
            label = _MARKET_LABELS.get(key, key)
            for ds, name in snap["holidays"].items():
                d = _to_date(ds)
                if d is None or not (start <= d <= end):
                    continue
                all_events.append(_mk_event(
                    _PREFIX + key, d, f"{label}休市", label, name))

        # ---- 中国内地：在线刷新（失败退快照） ----
        cn_holidays, cn_workdays, warns = await self._refresh_cn(start, end)
        errors.extend(warns)
        for ds, name in cn_holidays.items():
            d = _to_date(ds)
            if d is None or not (start <= d <= end):
                continue
            all_events.append(_mk_event(
                _CN_LAYER, d, "中国内地休市", "中国内地", name))
        for ds, name in cn_workdays.items():
            d = _to_date(ds)
            if d is None or not (start <= d <= end):
                continue
            # 调休上班日：标题直接带假日名，周末一眼看出哪天要上班
            all_events.append(_mk_event(
                _CN_WORK_LAYER, d, f"调休上班（{name}）", "中国内地", name))

        result = ImportResult(source=self.source_id, layer_id=_PREFIX + "*")
        result.fetched = len(all_events)
        result.inserted = len(all_events)  # 占位，真正统计由 db.upsert_event 完成
        if errors:
            result.error = "; ".join(errors)[:300]
        log.info("holidays fetch done: %d events, %d warnings",
                 len(all_events), len(errors))
        return all_events, result


# ---------------------------------------------------------------------------
# 工具
# ---------------------------------------------------------------------------

def _to_date(ds: str) -> date_t | None:
    try:
        return date_t.fromisoformat(ds)
    except (TypeError, ValueError):
        return None


def _mk_event(
    layer_id: str,
    d: date_t,
    title: str,
    market: str,
    holiday: str | None,
) -> Event:
    """构造一个休市事件。假日名进 extra + description，无名的照常出事件。"""
    extra: dict[str, Any] = {"market": market}
    if holiday:
        extra["holiday"] = holiday
    return Event(
        layer_id=layer_id,
        source="holidays",
        date=d,
        title=title,
        description=holiday or None,
        color=None,  # 跟随图层色
        source_ref=f"{layer_id}:{d.isoformat()}",
        extra=extra,
        sort_key=0,
    )


__all__ = ["HolidaysSource"]
