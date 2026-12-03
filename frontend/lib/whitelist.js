// 白名单没对齐(v1.5.9):健康检查报告 JSON 的 whitelist —— 哪条脚本在中间件上没登记 / 还是旧版本、属于哪份增量、
// 最省事怎么对齐(common/grmp/stale.py 写好的话,这里只照着摆)。页头下面一条提醒,两种风格共用,样式沿用 missed 那条。
// 12-03 现场:健康检查只报「布尔列转换错误」,看报告的人不知道是白名单没导增量。

import { esc } from './fmt.js';
import { glyph } from './ui.js';

/** 报告 JSON → 提示条;没有问题返回 ''。 */
export function whitelistBanner(d) {
  const w = d && d.whitelist;
  const items = (w && w.items) || [];
  if (!items.length) return '';
  const lines = items.map((x) => esc(x.text || x.script || '')).join('<br>');
  return `<div class="alert missed whitelist" data-lv="2">${glyph(2)}<div><b>白名单没对齐：${items.length} 条脚本在中间件上没登记或还是旧版本，对应的部分这次查不了</b>`
    + `<p>${lines}</p>${w.fix ? `<p>${esc(w.fix)}</p>` : ''}</div></div>`;
}
