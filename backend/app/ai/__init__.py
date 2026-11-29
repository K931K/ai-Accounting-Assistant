"""AI 能力目录：按职责拆文件，模块之间单向依赖，不在这里 import 子模块。

    client.py          模型传输与协议：连接池、超时、重试、错误归类、/chat/completions 组装与解析
    cleaning.py        模型输出字段清洗：金额、时间、类别、商户、置信度
    prompts.py         提示词与渲染：三类抽取模板、类别清单、参考时间、查账助手系统提示
    rules.py           无模型时的规则兜底：关键词判类别、正则取金额与时间
    text_extract.py    一句话记账：模型抽取、字段校验与修复重试
    receipt_extract.py 小票识别：视觉模型抽取与字段清洗
    query_parse.py     查账问句解析：类别、时间区间与意图
    chat.py            多轮会话编排：模型查账 → 本地解析两级降级，会话落库
    memory.py          多轮历史窗口：取最近消息作为模型上下文
    agent.py           多轮查账编排：function calling 工具循环
    tools.py           查账工具 schema 与分发
    tool_queries.py    查账工具执行：参数校验与 SQL 查询
"""
