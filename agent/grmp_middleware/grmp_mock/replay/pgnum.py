"""PostgreSQL / openGauss numeric 除法的结果小数位(numeric.c 的 select_div_scale),各家族共用这一份。

用法:pg_total_relation_size(oid) / 1024.0 / 1024.0 →
    pg_numeric_div(pg_numeric_div(Decimal(nbytes), Decimal("1024.0")), Decimal("1024.0"))
入参的显示小数位(dscale)取 Decimal 的指数:Decimal(540672) 是 0 位,Decimal("1024.0") 是 1 位;
结果按 rscale 四舍五入(ROUND_HALF_UP,同 numeric 的 round_var),指数即 rscale,str() 就是真库的文本。
  540672 B   → 0.51562500000000000000(20 位)
  47538176 B → 45.3359375000000000(16 位)
"""
from __future__ import annotations

import decimal
from typing import Tuple

NBASE_DIGITS = 4                 # DEC_DIGITS:numeric 按万进制存,一组 4 个十进制位
NUMERIC_MIN_SIG_DIGITS = 16      # 商至少保留的有效位
NUMERIC_MAX_DISPLAY_SCALE = 1000
_PRECISION = 80                  # 中间运算精度,够 bigint / 小数位上限用


def _weight_first(x: decimal.Decimal) -> Tuple[int, int]:
    """万进制下的权重与首个非零数字组(select_div_scale 里的 weight1 / firstdigit1);零给 (0, 0)。"""
    if x == 0:
        return 0, 0
    weight = x.adjusted() // NBASE_DIGITS
    return weight, int(abs(x).scaleb(-NBASE_DIGITS * weight))


def _dscale(x: decimal.Decimal) -> int:
    return max(0, -int(x.as_tuple().exponent))


def pg_numeric_div(a: decimal.Decimal, b: decimal.Decimal) -> decimal.Decimal:
    """a / b,结果小数位与真库一致。b 为零时抛 ZeroDivisionError(真库报 division by zero)。"""
    if not isinstance(a, decimal.Decimal) or not isinstance(b, decimal.Decimal):
        raise TypeError("pg_numeric_div 只收 Decimal:%r / %r" % (a, b))
    if b == 0:
        raise ZeroDivisionError("division by zero")
    (w1, f1), (w2, f2) = _weight_first(a), _weight_first(b)
    qweight = w1 - w2 - (1 if f1 <= f2 else 0)
    rscale = max(NUMERIC_MIN_SIG_DIGITS - qweight * NBASE_DIGITS, _dscale(a), _dscale(b), 0)
    rscale = min(rscale, NUMERIC_MAX_DISPLAY_SCALE)
    with decimal.localcontext() as ctx:
        ctx.prec = _PRECISION
        return (a / b).quantize(decimal.Decimal(1).scaleb(-rscale), rounding=decimal.ROUND_HALF_UP)
