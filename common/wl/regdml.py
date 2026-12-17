"""三级申请的登记语句:与交付的 docs/delivery/scripts.sql 同一形态的 22 列 INSERT(grmp.script_config,scene='AGENT')。

id 用 grmp.script_config_seq.nextval、多一列 uuid、create_user / last_modify_user 填工号(GSDB_WL_USER_ID,没配写 <工号>)、
create_time 写 now()。parameter_config 由 common.grmp.script.ScriptRecord 生成 —— 与我方条目同一个函数,键名、键序、
无空格、dbName 写法逐字一致。执行库 business → database_type 'appbusiness'(参数前加 dbName),否则 'postgres'。
"""
from __future__ import annotations

from typing import Sequence, Tuple

from ..grmp import routing
from ..grmp.placeholder import ParamDef
from ..grmp.script import ScriptRecord

TABLE = "grmp.script_config"
COLUMNS = ("id, script_type, script_name, database_type, refered_appbusiness, kernel_version, region, "
           "deployment_form, execute_node_type, cluster_deployment_mode, script_content, parameter_config, "
           "scene, is_valid, create_user, create_time, last_modify_user, last_modify_time, is_asyn, "
           "\"extend\", compliance_mode, uuid")


def quote(text: str) -> str:
    """SQL 字符串字面量:单引号成对转义,换行原样保留(与交付 DML 一致)。"""
    return "'" + str(text).replace("'", "''") + "'"


def database_type(exec_db: str) -> str:
    return routing.APPBUSINESS if exec_db == "business" else routing.POSTGRES


def record_of(script_name: str, content: str, params: Sequence[Tuple[str, str]], exec_db: str) -> ScriptRecord:
    """(名字, 类型) 列表 → ScriptRecord(只用它的 parameter_config,不登记任何东西)。"""
    defs = tuple(ParamDef(key=name, type=kind) for name, kind in params)
    return ScriptRecord(script_name=script_name, script_content=content, params=defs,
                        database_type=database_type(exec_db))


def insert_statement(record: ScriptRecord, user: str) -> str:
    """一条登记语句(单行 INSERT,正文里的换行原样保留)。"""
    return ("INSERT INTO %s (%s) VALUES (grmp.script_config_seq.nextval, 'SQL', %s, %s, 1, 'ALL', NULL, NULL, NULL, "
            "'centralization', %s, %s, 'AGENT', 1, %s, now(), %s, NULL, 0, NULL, 'ALL', uuid());"
            % (TABLE, COLUMNS, quote(record.script_name), quote(record.database_type), quote(record.script_content),
               quote(record.parameter_config), quote(user), quote(user)))


def body_text(sql: str) -> str:
    """申请 SQL → 登记的正文:去首尾空白、补分号、末尾一个换行(与我方登记正文同形)。"""
    text = (sql or "").strip()
    if not text.endswith(";"):
        text += ";"
    return text + "\n"
