"""清理脚本失配时，按现有只读权限补查。区分完整读数、有限线索和未知。"""
from __future__ import annotations

if __name__ == "__main__":  # 内部模块,不单独运行:说明该用哪个入口后退出(见 notentry.py)
    import notentry
    raise SystemExit(notentry.refuse(__file__))

from common.grmp import stale
from common.grmp.values import is_null
from common.wl import supplement

_LIMITS = {
    "vacuum.freeze_age": "库级冻结年龄未核实，现有库统计不含冻结事务号。",
    "vacuum.table_freeze_age": "表级冻结年龄未核实，表大小不能替代冻结事务号。",
    "vacuum.xid_lag": "没有等价的事务号读数，推进跨度未核实。",
    "vacuum.xmin_holder": "无法确定最老 xmin 持有者。长事务只作候选，不代表实际持有。",
}


class Recovery:
    """每份报告独立复用会话快照，禁止把其他会话 SQL 或无关参数写入补查结果。"""

    def __init__(self, runner):
        self.runner = runner
        self.notes = {}
        self.activity = None

    def __getattr__(self, key):
        return getattr(self.runner, key)

    def run(self, script, values=None):
        try:
            return self.runner.run(script, values)
        except stale.StaleScriptError:
            if script in _LIMITS:
                self.notes[script] = _LIMITS[script]
            elif script in ("vacuum.autovac_settings", "vacuum.autovac_workers", "lockwait.chain",
                            "vacuum.bloat_estimate", "vacuum.oldest_xmin"):
                result = self._read(script)
                if result is not None:
                    return result
            raise

    def _read(self, script):
        activity = script in ("vacuum.autovac_workers", "vacuum.oldest_xmin")
        if not activity or self.activity is None:
            data = supplement.vacuum_aux(self.runner, script)
            if activity:
                self.activity = data
        else:
            data = self.activity
        rows = data.rows
        self.notes[script] = data.source + " 未取得完整结果，该项未核实。" + data.note
        if not rows or not all(isinstance(r, dict) for r in rows):
            return None
        if script == "vacuum.autovac_settings":
            gucs = [{"name": r["name"], "setting": r["setting"]} for r in rows
                    if isinstance(r.get("name"), str) and r["name"].startswith(("autovacuum", "vacuum_cost"))
                    and not is_null(r.get("setting"))]
            if not gucs:
                return None
            self.notes[script] = "%s 补回 %d 项清理参数。%s" % (data.source, len(gucs), data.note)
            return gucs
        if script == "vacuum.autovac_workers":
            matches = [{"pid": r["pid"], "sessionid": r.get("sessionid"), "query": r["query"], "xact_age_s": None}
                       for r in rows if not is_null(r.get("pid")) and str(r.get("query") or "").startswith("autovacuum:")]
            if not matches:
                return None
            self.notes[script] = ("%s 可见 %d 个清理线程，仅为可见范围，运行时长未知。%s"
                                  % (data.source, len(matches), data.note))
            return matches
        if script == "lockwait.chain":
            if data.note or any("sessionid" not in r or "block_sessionid" not in r for r in rows):
                return None
            edges = [{"sessionid": r["sessionid"], "block_sessionid": r["block_sessionid"]} for r in rows
                     if not is_null(r["block_sessionid"]) and not is_null(r["sessionid"])
                     and str(r["block_sessionid"]) not in ("0", str(r["sessionid"]))]
            self.notes[script] = "%s 补回等待边 %d 条。" % (data.source, len(edges))
            return edges
        if script == "vacuum.oldest_xmin" and all("xact_start" in r and "state" in r for r in rows):
            n = sum(not is_null(r["xact_start"]) and r["state"] in ("active", "idle in transaction") for r in rows)
            self.notes[script] = ("%s 当前可见 %d 个活动或事务内空闲的事务。不能据此定位最老 xmin，"
                                  "未覆盖两阶段事务与复制槽。%s" % (data.source, n, data.note))
        if script == "vacuum.bloat_estimate" and all(str(r.get("table_bytes")).isdigit() for r in rows):
            self.notes[script] = ("%s 补查到业务库 %d 张表的大小，最大表本体 %d 字节。"
                                  "缺少平均行宽，膨胀率未核实。%s"
                                  % (data.source, len(rows), max(int(r["table_bytes"]) for r in rows), data.note))
        # 部分线索只进说明，不把缺少关键列的行送进风险规则。
        return None
