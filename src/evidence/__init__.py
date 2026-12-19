"""证据层（D-130）：公告原始归档 + PIT 查询 + 引用/简报。

设计原则：Evidence Proxy 是唯一出网点；原文不可变；`available_at` 是 PIT 唯一依据；
简报中的每个事实必须能回溯到 evidence id / URL；LLM 不产生数字、不接交易。
"""
