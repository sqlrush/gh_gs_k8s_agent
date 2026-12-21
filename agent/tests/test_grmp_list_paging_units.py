"""接口一翻页(GrmpClient.list_operations / has_next_page):有 hasNextPage 照它;没有时按规范定义的 total ——
本页为空或已取条数 ≥ total 就停(短页但 total 说还有时继续);两者都没有时靠空页 / 短页停;翻页有上限,到上限报错且不缓存。
(2026-12-17 GRMP 规范审计 R6:hasNextPage 只出现在响应示例里,规范 PageHelper 定义的是 total。)"""
from __future__ import annotations

import pathlib
import sys

import pytest

_ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_ROOT))

from common.grmp import client as gc, ops_cache  # noqa: E402
from common.grmp.client import GrmpClient, GrmpError  # noqa: E402

DATA_IP = "192.0.2.10"
BASE_URL = "http://grmp-paging-test.local:8770"
LIMIT = 3


def _items(n):
    return [{"id": str(i + 1), "cmd_name": "s%d" % (i + 1), "param": []} for i in range(n)]


class _Paged(GrmpClient):
    """接口一按 page(offset, limit) 回 result;记下每次请求的 (offset, limit)。不走网络。"""

    def __init__(self, page):
        super().__init__(base_url=BASE_URL, token="t", data_ip=DATA_IP, path_prefix="/p")
        self._page = page
        self.requests = []

    def _post(self, path, payload):
        self.requests.append((payload["offset"], payload["limit"]))
        return {"code": "0", "result": self._page(payload["offset"], payload["limit"])}


def _slice(items, offset, limit):
    return items[(offset - 1) * limit: offset * limit]


@pytest.fixture(autouse=True)
def _small_pages(tmp_path, monkeypatch):
    monkeypatch.setenv("GSDB_HOME", str(tmp_path))
    monkeypatch.setattr(gc, "LIST_PAGE_SIZE", LIMIT)


def _cached():
    return ops_cache.cache_path(BASE_URL, "", "/p/common-operations", DATA_IP).exists()


# ---------------------------------------------------------------- 只有 total

@pytest.mark.parametrize("n, total, pages", [
    (6, 6, 2),          # 恰好整页:取够 total 就停,不多要一页空页
    (7, 7, 3),          # 最后一页短页
    (6, "6", 2),        # total 是数字串
    (2, 2, 1),          # 一页就完
])
def test_total_only(n, total, pages):
    items = _items(n)
    c = _Paged(lambda o, l: {"total": total, "list": _slice(items, o, l)})
    assert c.list_operations() == items
    assert c.requests == [(p, LIMIT) for p in range(1, pages + 1)]
    assert _cached()


def test_total_keeps_paging_when_middleware_caps_page_size():
    items, cap = _items(5), LIMIT - 1                    # 中间件把每页静默压到 limit 以下、不给 hasNextPage
    c = _Paged(lambda o, l: {"total": len(items), "list": items[(o - 1) * cap: o * cap]})
    assert c.list_operations() == items and len(c.requests) == 3


def test_total_that_is_not_a_number_falls_back_to_short_or_empty_page():
    items = _items(6)
    c = _Paged(lambda o, l: {"total": "未知", "list": _slice(items, o, l)})
    assert c.list_operations() == items and len(c.requests) == 3      # 第 3 页为空才停


# ---------------------------------------------------------------- 只有 hasNextPage(照旧)

def test_has_next_page_only_is_followed_as_before():
    items = _items(7)
    c = _Paged(lambda o, l: {"hasNextPage": o * l < len(items), "list": _slice(items, o, l)})
    assert c.list_operations() == items and len(c.requests) == 3


def test_has_next_page_wins_over_short_page_and_total():
    pages = {1: {"hasNextPage": True, "total": 2, "list": _items(2)},          # 短页、total 已够,仍按 hasNextPage 翻
             2: {"hasNextPage": False, "total": 99, "list": _items(3)[2:]}}    # total 说还有,按 hasNextPage 停
    c = _Paged(lambda o, l: pages[o])
    assert [d["id"] for d in c.list_operations()] == ["1", "2", "3"] and len(c.requests) == 2


def test_has_next_page_string_false_stops():
    c = _Paged(lambda o, l: {"hasNextPage": "false", "list": _items(LIMIT)})
    assert len(c.list_operations()) == LIMIT and len(c.requests) == 1


# ---------------------------------------------------------------- 两者都没有

@pytest.mark.parametrize("n, pages", [(7, 3), (6, 3), (0, 1)])    # 7:短页停;6:整页后空页停;0:首页为空
def test_neither_stops_on_short_or_empty_page(n, pages):
    items = _items(n)
    c = _Paged(lambda o, l: {"list": _slice(items, o, l)})
    assert c.list_operations() == items and len(c.requests) == pages
    assert _cached() is bool(items)                       # 空清单不落磁盘缓存(ops_cache.save 原有行为)


# ---------------------------------------------------------------- 页数上限

def _page_of(offset):
    """第 offset 页的一整页新条目(id 不与别的页重复)。"""
    return [{"id": "p%d-%d" % (offset, i), "cmd_name": "s", "param": []} for i in range(LIMIT)]


def test_page_cap_raises_and_does_not_cache(monkeypatch):
    monkeypatch.setattr(gc, "LIST_MAX_PAGES", 4)
    c = _Paged(lambda o, l: {"hasNextPage": True, "list": _page_of(o)})     # 永远说还有
    with pytest.raises(GrmpError, match="翻了 4 页"):
        c.list_operations()
    assert len(c.requests) == 4 and not _cached()


def test_page_cap_also_guards_total_only(monkeypatch):
    monkeypatch.setattr(gc, "LIST_MAX_PAGES", 3)
    c = _Paged(lambda o, l: {"total": 10 ** 6, "list": _page_of(o)})
    with pytest.raises(GrmpError):
        c.list_operations()
    assert len(c.requests) == 3


# ---------------------------------------------------------------- 中间件不认 offset:每页回同一批

@pytest.mark.parametrize("extra", [{"hasNextPage": True}, {"total": 1500}, {}])
def test_same_page_every_time_stops_without_duplicates(extra):
    items = _items(LIMIT)
    c = _Paged(lambda o, l: dict(extra, list=list(items)))
    assert c.list_operations() == items and len(c.requests) == 2      # 第 2 页没有新条目就停
    assert _cached()


def test_overlapping_pages_keep_each_id_once():
    pages = {1: _items(LIMIT), 2: _items(LIMIT + 2)[1:], 3: []}           # 第 2 页与第 1 页有重叠
    c = _Paged(lambda o, l: {"total": LIMIT + 2, "list": pages[o]})
    assert [d["id"] for d in c.list_operations()] == [str(i + 1) for i in range(LIMIT + 2)]


def test_new_items_does_not_touch_its_input():
    items, seen = _items(2) + [{"cmd_name": "no-id"}], frozenset({"1"})
    before = [dict(d) for d in items]
    assert [d.get("id") for d in gc.new_items(items, seen)] == ["2", None]
    assert items == before and seen == frozenset({"1"})


# ---------------------------------------------------------------- 判定函数本身

@pytest.mark.parametrize("result, page_count, fetched, expected", [
    ({"hasNextPage": True}, 0, 0, True),
    ({"hasNextPage": False, "total": 100}, 3, 3, False),
    ({"hasNextPage": "TRUE"}, 3, 3, True),
    ({"hasNextPage": None, "total": 9}, 3, 6, True),       # 显式 null 当作没给
    ({"total": 9}, 3, 9, False),
    ({"total": 9}, 3, 6, True),
    ({"total": 9}, 2, 8, True),                            # 短页但 total 说还有:继续
    ({"total": 9}, 2, 9, False),                           # 短页且已取够
    ({"total": 9}, 0, 6, False),                           # 空页
    ({"total": True}, 3, 3, True),                         # 布尔不当计数
    ({}, 3, 3, True),
    ({}, 2, 2, False),
])
def test_has_next_page_rules(result, page_count, fetched, expected):
    assert gc.has_next_page(result, page_count, fetched, LIMIT) is expected
