"""巡检档的最后收口:修正机会用完、或采集时间已到时,先按台账预填的提交块收尾。

**为什么要有。** 证据门连退三次(或过了采集截止线)后,诊断脚本 render 走 _close_out:先试把模型的确证根因改成
潜在根因(potential_fallback),不行就降级成「根因还不能确定」,最高级别只有 P2。可巡检台账里常常已有能定级的急性实测
(一百多个会话等锁、动态内存过了告警档),inspect.py submit 给出的预填提交块照抄就能过证据门、定成 P0 —— 只是较弱的
模型没照抄,自己写的判断三次都没过,好结论就被降级吞掉了。

所以巡检档下(台账带巡检标记),收口前先把 submit_block 按台账现算的那份预填判断(与 inspect.py submit 给的同一份)
交给同一个证据门:
  · 过了,就按它收尾:写作素材照常出,回执写明「<原因>，已按台账预填的提交块收尾」,定级仍由 finish 按 severity 规则定;
  · 预填的是「查不全」(inconclusive)时,先让原来的兜底(按潜在根因收口)试,不行再用它;
  · 预填块也过不了、原来的兜底也给不出结果时,预填块只差「先例没采用」(gate4.precedent_not_adopted)的,把这几条先例
    记成「关系尚未核清」再过一次门(与 render 收口时模型判断走的 precedent_waiver 同一条路,其余规则照旧),过了且不是
    「查不全」就按它收尾(v1.7.7:首诊候选只差几条先例的,原来降级成 P2);
  · 都不成,保持原来的降级,一字不变。
模型自己交的是巡检异常(issues_found)时排在最前的是原来的兜底(v1.7.8):它保留模型的判断、只把没过核对的处置换成
按台账实测写的合格写法(evidence/close_salvage.keep_health,级别只降不升);修补不成再走上面的顺序。原来只差处置写法
的判断(复制槽、空闲事务这类 P1)在收口时整份降级成 P2。
诊断档(没有巡检标记的台账)不经过这里。挂点是诊断脚本 _close_out 的 fallback 回调,不另起一套收口。
"""
from __future__ import annotations

import json
import pathlib
from typing import Any, Callable, Mapping, Optional

INCONCLUSIVE = "inconclusive"
ISSUES = "issues_found"
NOTE = "%s，已按台账预填的提交块收尾。"
CORRECTION_REASON = "修正机会用完或采集时间已到，改用按台账预填的提交块（与 inspect.py submit 给的同一份）"


def _state(ledger: Any) -> Mapping[str, Any]:
    from . import workdir
    work = str((getattr(ledger, "inspect", None) or {}).get("work") or "")
    if not work:
        return {}
    try:
        return workdir.load_state(pathlib.Path(work))
    except (OSError, ValueError):
        return {}


def prefilled_judgment(ledger: Any) -> Optional[Mapping[str, Any]]:
    """按台账现算的预填判断(提交块最后那段 JSON);不是巡检台账、生成或解析失败为 None。"""
    from . import submit_block
    if not getattr(ledger, "is_inspect", False):
        return None
    state = _state(ledger)
    try:
        text = submit_block.block(ledger, state, "inspect.py", collect_ok=False)
        lines = text.rstrip("\n").split("\n")
        data = json.loads(lines[-2]) if len(lines) >= 3 and lines[-1].strip() == "JSON" else None
    except Exception:                 # noqa: BLE001 —— 预填只是收口的一条路:出错就当没有,走原来的兜底
        return None
    return data if isinstance(data, Mapping) else None


def prefilled_submission(ledger: Any, *, env_profile: Any = None, catalog: Any = None,
                         waive_precedents: bool = False) -> Any:
    """预填判断过同一个证据门;过了返回 Submission,否则 None。waive_precedents:只差先例没采用时按「关系尚未核清」
    再过一次(submission.waive_pending_precedents)。"""
    from ..evidence.corrections import Correction
    from ..evidence.submission import prepare_submission, waive_pending_precedents
    data = prefilled_judgment(ledger)
    if data is None:
        return None
    note = Correction("judgment", "", str(data.get("status") or ""), CORRECTION_REASON)
    try:
        got = prepare_submission(ledger, dict(data), env_profile=env_profile, catalog=catalog,
                                 initial_corrections=(note,))
        if not got.result.ok and waive_precedents:
            return waive_pending_precedents(ledger, dict(data), got, notes=(note,), env_profile=env_profile,
                                            catalog=catalog)
    except Exception:                 # noqa: BLE001 —— 同上:不让收口本身出错
        return None
    return got if got.result.ok else None


class Chained:
    """收口回调:模型交的是巡检异常时先试原来的兜底(保留判断、修补处置);其余先试预填块(预填是「查不全」时排在
    原兜底之后),再试原来的兜底;都不成时再试先例豁免后的预填块(不是「查不全」的才用)。用了预填块时 close_note
    是要打给模型的那句的模板(一个 %s 填收口原因,诊断脚本 _close_out 读它;没用时为空串,照原来的说法)。"""

    def __init__(self, ledger: Any, fallback: Optional[Callable[[], Any]], *, env_profile: Any = None,
                 catalog: Any = None) -> None:
        self._ledger, self._fallback = ledger, fallback
        self._profile, self._catalog = env_profile, catalog
        self.close_note = ""

    def _model_status(self) -> str:
        submission = getattr(self._fallback, "submission", None)
        return str(getattr(getattr(submission, "judgment", None), "status", "") or "")

    def __call__(self) -> Any:
        theirs = None
        if self._model_status() == ISSUES and self._fallback:
            # 模型自己交的巡检异常:先保留它的判断、只修补没过核对的处置(close_salvage.keep_health),
            # 标题、影响、数据解读都是它按实测写的,比按台账现算的预填更贴题;修补不成再按下面的顺序试
            theirs = self._fallback()
            if theirs is not None:
                self.close_note = getattr(self._fallback, "close_note", "")
                return theirs
        mine = prefilled_submission(self._ledger, env_profile=self._profile, catalog=self._catalog)
        if mine is not None and mine.judgment.status != INCONCLUSIVE:
            self.close_note = NOTE
            return mine
        if theirs is None and self._model_status() != ISSUES:
            theirs = self._fallback() if self._fallback else None
        if theirs is None and mine is None:
            waived = prefilled_submission(self._ledger, env_profile=self._profile, catalog=self._catalog,
                                          waive_precedents=True)
            if waived is not None and waived.judgment.status != INCONCLUSIVE:
                self.close_note = NOTE
                return waived
        if theirs is not None or mine is None:
            # 原兜底自带说法(如去掉已知缺陷归因后收口,evidence/submission.DefectCloseOut)时照它说
            self.close_note = getattr(self._fallback, "close_note", "") if theirs is not None else ""
            return theirs
        self.close_note = NOTE
        return mine


def chained(ledger: Any, fallback: Optional[Callable[[], Any]], *, env_profile: Any = None,
            catalog: Any = None) -> Callable[[], Any]:
    """巡检台账换成 Chained;诊断台账原样返回 fallback(行为不变)。"""
    if not getattr(ledger, "is_inspect", False):
        return fallback
    return Chained(ledger, fallback, env_profile=env_profile, catalog=catalog)


__all__ = ["CORRECTION_REASON", "Chained", "NOTE", "chained", "prefilled_judgment", "prefilled_submission"]
