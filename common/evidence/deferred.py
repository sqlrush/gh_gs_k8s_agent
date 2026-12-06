"""到首诊截止时，发布运行时保存的那一次真实字段退回所对应的缺证包。"""
from __future__ import annotations

import json
import sys
from pathlib import Path


def publish(data):
    from common.evidence.pack import ConclusionPack, save_pack
    from common.memory.store import record_conclusion

    pack = ConclusionPack.from_dict(data)
    if not (pack.degraded and pack.status == "inconclusive" and pack.ledger_id and pack.pack_id and pack.rendered_markdown):
        raise ValueError("缺少已核验的缺证结论")
    save_pack(pack)
    record_conclusion(pack.instance_key, pack)


if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
    publish(json.load(sys.stdin))
