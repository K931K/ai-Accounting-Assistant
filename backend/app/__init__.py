"""记账助手后端。

目录分工：
    main.py                   应用入口：建表、CORS、挂路由
    api/routes/               各业务接口，一个业务一个文件
    api/dependencies.py       路由依赖：请求级数据库连接
    core/config.py            配置：数据库参数、脚本路径、版本号
    core/database.py          连接、建库建表与补列
    core/errors.py            统一错误结构与异常处理器
    models.py                 类别与来源枚举、数据库行结构
    schemas.py                接口请求与响应模型
    operations.py             全部 SQL 与行映射
    utils.py                  时区校验、金额元分换算
    ai/client.py              模型传输与协议：超时、重试、错误归类、请求与响应解析
    ai/cleaning.py            模型输出字段清洗：金额、时间、类别、商户、置信度
    ai/prompts.py             提示词与提示词渲染
    ai/rules.py               无模型时的规则兜底解析
    ai/text_extract.py        一句话记账抽取
    ai/receipt_extract.py     小票识别
    ai/query_parse.py         查账问句解析
    ai/chat.py                多轮对话编排与本地兜底
    ai/memory.py              多轮历史窗口
    ai/agent.py               多轮查账的工具调用循环
    ai/tools.py               查账工具 schema 与分发
    ai/tool_queries.py        查账工具执行与参数校验
"""
