# 示例知识库(全部虚构)

由 build_sample.py 生成:27 案例(含 5 个金丝雀、3 组现象相同根因不同的反例,带区分证据)、12 条规范条款、六类类型化条目各一两条(画像 / 手册 / 缺陷 / 基线 / 产品文档 / Wiki)、三元组与别名表、黄金查询集;已知缺陷 KD-0002 连进图谱(`graph/defects.yaml`:根因 -identified_as-> 缺陷 -handled_by-> 规避处置)。

用法:复制本目录为 `<kb>/`,按需写 `kb.yaml`(embeddings、可选的 Neo4j),然后 `kb.py setup && kb.py index && kb.py eval`。
