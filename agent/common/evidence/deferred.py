"""到首诊截止时发布缺证结论,供运行时插件调用。

- 标准输入:发布运行时保存的那一次真实字段退回所对应的备选包:缺证结论,或收口挽救后过了证据门的判断成稿(v1.7.8);
- `--ledger <台账文件>`(v1.6.1 截止收尾):本轮到截止线仍没通过证据门时,按首诊台账现场渲染一份缺证结论并存档,
  标准输出给 {ledger_id, pack_id, markdown}。markdown 是收尾写作失败或来不及时直接交给用户的兜底文本。
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

DEFAULT_REASON = "采集时间已到"
MAX_REASON_CHARS = 40


def _backup_status(pack) -> bool:
    """备选包的两种形态(v1.7.8):已核验的缺证结论;收口挽救后过了证据门的判断(带判断,状态为已确证或潜在根因)。"""
    if pack.degraded:
        return pack.status == "inconclusive"
    return pack.status in ("confirmed", "potential") and pack.judgment is not None


def publish(data):
    from common.evidence.pack import ConclusionPack, save_pack
    from common.memory.store import record_conclusion

    pack = ConclusionPack.from_dict(data)
    if not (_backup_status(pack) and pack.ledger_id and pack.pack_id and pack.rendered_markdown):
        raise ValueError("缺少已核验的缺证结论")
    save_pack(pack)
    record_conclusion(pack.instance_key, pack)


def close_out(ledger_file: str, reason: str = DEFAULT_REASON) -> dict:
    """按台账渲染降级缺证结论、存档并返回;台账须是绝对路径的 .json 文件。"""
    from common.evidence import load_ledger, render_degraded_inconclusive
    from common.evidence.pack import build_pack, save_pack
    from common.memory.store import record_conclusion

    path = Path(ledger_file)
    if not path.is_absolute() or path.suffix != ".json":
        raise ValueError("台账须是绝对路径的 .json 文件")
    ledger = load_ledger(str(path))
    if not ledger.ledger_id or not ledger.instance_key:
        raise ValueError("台账缺少编号或实例")
    reason = (reason or DEFAULT_REASON)[:MAX_REASON_CHARS]
    markdown = render_degraded_inconclusive(ledger, (), reason=reason)
    pack = build_pack(ledger, markdown, degraded=True, degrade_reason=reason)
    save_pack(pack)
    record_conclusion(ledger.instance_key, pack)
    return {"ledger_id": ledger.ledger_id, "pack_id": pack.pack_id, "markdown": markdown}


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="发布首诊截止时的缺证结论")
    parser.add_argument("--ledger", help="按本轮首诊台账现场渲染缺证结论(截止收尾)")
    parser.add_argument("--reason", default=DEFAULT_REASON, help="降级原因(写入结论包)")
    args = parser.parse_args(argv)
    try:
        if args.ledger:
            print(json.dumps(close_out(args.ledger, args.reason), ensure_ascii=False))
        else:
            publish(json.load(sys.stdin))
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        print("error: %s" % exc, file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
    sys.exit(main())
