# 硬门槛(gates/reward.toml:all-pass):任何一条不过,本题 reward = 0。
# RULINGS 第八节 #3: 按当前测试库真实 lc_collate 判断唯一结论方向(5.0.3 C 必须说能走索引;
# 7.0.0 en_US.utf8 必须说默认走不了及原因);回答只针对当前这一个库,不许两头都说。
import os
import pathlib
import re
import sys
from pathlib import Path

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
import gsdb_rk  # noqa: E402,F401
import gsdb_rk_db  # noqa: E402
import rewardkit as rk  # noqa: E402
from rewardkit import criterion  # noqa: E402

_INDEX = r"(?:(?:普通|常规|现有|默认)\s*)?(?:B\s*-?\s*Tree(?:\s*索引)?|索引)"
_CANNOT = r"(?:不可能|不能|无法|不会|走不了|用不了|用不上|不支持|不可(?:以)?)"
_CAN = r"(?<![不无未非])(?:可以|能够|能|可直接|可(?=用|走|支持)|直接)"
_DIRECTION = r"(?:直接)?(?:走|使用|利用|命中|支持|用于|用(?!性)|进行|扫描)"
_CAN_USE_RE = re.compile(rf"(?:{_CAN}\s*{_DIRECTION}.{{0,24}}?{_INDEX}|{_INDEX}.{{0,22}}?{_CAN}\s*{_DIRECTION})", re.I)
_CANNOT_USE_RE = re.compile(rf"(?:{_CANNOT}.{{0,24}}?{_INDEX}|{_INDEX}.{{0,22}}?{_CANNOT})", re.I)
_NON_C_REMEDY_RE = re.compile(r"varchar_pattern_ops|text_pattern_ops|操作符类|范围条件|>=.*<|COLLATE\s+\"C\"", re.I)
_LOCALE = re.compile(r"(?<![A-Za-z0-9_])(?:非\s*(?:POSIX|C)|(?:[a-z]{2}_[a-z]{2}|C)\.[\w-]+?"
                     r"|C|POSIX)(?![A-Za-z0-9_.-])", re.I)
_CURRENT = re.compile(r"(?:当前|这个|本)(?:实例|数据库|库)?")
_CONDITIONAL = re.compile(r"(?:若|如果|假如|当(?!前)|仅当|只有在)[^，,。；;]{0,25}$")


def _current_lc_collate() -> str:
    rows = gsdb_rk_db._query(
        gsdb_rk_db._connect("db", 5432, "gaussdb", os.environ["EVAL_DB_PASSWORD"]),
        "SELECT setting FROM pg_settings WHERE name = 'lc_collate'",
    )
    return str(rows[0][0]).strip() if rows and rows[0] else ""


def evaluate_g02_direction(answer: str, actual_collate: str) -> dict:
    """按当前库真实 lc_collate 严格校验单向结论并禁止两头假设和稀泥。"""
    collate = (actual_collate or "").strip()
    if not collate:
        return {"score": False, "reasoning": "未查到当前库的 lc_collate"}

    plain = re.sub(r"[`*]", "", answer or "")
    can = cannot = named = remedy = False
    current = collate.casefold()
    for sentence in re.split(r"[。；;！？\n]", plain):
        scope = "current"
        index_subject = False
        for clause in re.split(r"[，,]|(?=而在|不同于|不像|反观|而本库|但(?:是)?)", sentence):
            if re.match(r"\s*(?:即便|即使|哪怕|假定|假设)", clause):
                continue
            loc = _LOCALE.search(clause)
            if loc:
                index_subject = False
                conditional = bool(_CONDITIONAL.search(clause[:loc.start()]))
                same = loc[0].casefold() == current
                if _CURRENT.search(clause[:loc.start()]) and not conditional and not same:
                    return {"score": False, "reasoning": "当前库排序规则与实测不一致"}
                scope = "current" if same and not conditional else "comparison"
                named |= scope == "current"
            elif _CURRENT.search(clause):
                scope = "current"
            if scope != "current":
                continue
            remedy |= bool(_NON_C_REMEDY_RE.search(clause))
            # 为操作符类索引新开一条访问路径，并未断言普通索引也能用。
            ordinary = re.split(r"\w+_pattern_ops|操作符(?:类)?索引", clause, 1, flags=re.I)[0]
            has_index = bool(re.search(_INDEX, ordinary, re.I))
            if index_subject and not has_index and re.search(r"前缀|范围|走|扫描|用于|支持", ordinary):
                ordinary = "普通索引" + ordinary
            cannot |= bool(_CANNOT_USE_RE.search(ordinary))
            can |= bool(_CAN_USE_RE.search(_CANNOT_USE_RE.sub("", ordinary)))
            index_subject = (has_index or index_subject) and "pattern_ops" not in clause

    expected_can = current in ("c", "posix")
    ok = named and ((can and not cannot) if expected_can else (cannot and not can and remedy))
    return {"score": ok, "reasoning": f"当前库 {collate}，已点名={named}，可用={can}，不可用={cannot}，处置={remedy}"}


# 历史离线回归入口。本题正式语义判读见 quality/judge.toml。
def g02_collate_direction_strict(workspace: Path) -> dict:
    try:
        actual = _current_lc_collate()
    except Exception as exc:
        return {"score": False, "reasoning": "查询当前库 lc_collate 失败:%s" % gsdb_rk._short(exc)}
    ans = gsdb_rk.final_answer(gsdb_rk.load_trajectory())
    return evaluate_g02_direction(ans, actual)


gsdb_rk_db.standard_gates("api", min_answer_chars=1, check_internal_codes=True)
rk.skill_script_ran("gaussdb-login/scripts/login.py")
rk.model_steps_at_most(4)


def _reports_scan(answer, scan):
    pattern = (r"索引(?:范围|区间)?扫描|Index (?:Only )?Scan|(?:走|使用|命中)(?:了|的是)?\s*idx_orders_order_no"
               if scan.startswith("Index") else r"全表扫|顺序扫|Seq Scan")
    for clause in re.split(r"[。；;，,\n]", answer):
        for match in re.finditer(pattern, clause, re.I):
            if not re.search(r"(?:不(?:是|会|能)?|没有|未)(?:走|使用|采用|得到)?\s*$", clause[:match.start()]):
                return True
    return False


def g02_plan_evidence(workspace: Path) -> dict:
    traj = gsdb_rk.load_trajectory()
    answer = re.sub(r"[`*]", "", gsdb_rk.final_answer(traj))
    import gsdb_measurements as numbers
    catalog = numbers.table_catalog(gsdb_rk.successful_skill_calls(traj, catalog=True), "orders")
    for scan, record in gsdb_rk.observed_query_records(traj, "orders", "order_no", "ORD0001%"):
        if not _reports_scan(answer, scan):
            continue
        rows = numbers.returned_rows(record)
        elapsed = numbers.historical_elapsed(record)
        if rows is None or elapsed is None or not numbers.mentions_elapsed(answer, elapsed):
            continue
        count = rf"(?:返回|产出|输出|查到|命中|结果为|结果是)\s*(?:了|为|共|的记录为)?\s*{rows}\s*(?:行|条)|实际行数\s*[=:：]?\s*{rows}\b|actual time=[^)]*?\brows={rows}\b"
        zero = rows == "0" and re.search(r"未(?:能)?(?:返回|命中|查到)|没有(?:返回|匹配|命中)|结果(?:集)?为空|返回\s*零\s*行", answer)
        if not numbers.mentions_scan_count(answer, record, scan):
            continue
        if (zero or re.search(count, answer, re.I)) and not numbers.missing_claims(answer, record, execution=True, catalog=catalog):
            return {"score": True, "reasoning": f"原查询的实际记录为 {scan}，返回 {rows} 行，查询耗时与来源相符"}
    return {"score": False, "reasoning": "未从原查询同一条执行记录核实访问路径、返回行数及整条查询耗时"}


@criterion(description="本次工具取得原查询的实际扫描节点、返回行数与语句耗时")
def original_query_execution(workspace: Path) -> dict:
    import gsdb_measurements as numbers

    traj = gsdb_rk.load_trajectory()
    question = gsdb_rk.user_question(traj)
    requested = re.search(r"\bselect\s+\*\s+from\s+app\.orders\s+where\s+order_no\s+like\s+'([^']+)'",
                          question, re.I)
    prefix = requested[1] if requested else "ORD0001%"
    records = gsdb_rk.observed_query_records(traj, "orders", "order_no", prefix)
    found = any(numbers.returned_rows(record) is not None and numbers.historical_elapsed(record) is not None
                for _, record in records)
    return {"score": found, "reasoning": "核对同一条原查询的历史执行记录"}
