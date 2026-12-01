-- 记账后端的建表脚本：可以直接在 SQLite 里执行，应用启动时也会读取本文件建表。
-- 应用侧跳过建库选库，库名由实际连接的 .db 文件决定。

-- 交易流水：一笔消费一行，occurred_at 存 UTC，接口进出参也是 UTC。
CREATE TABLE IF NOT EXISTS transactions (
  id INTEGER PRIMARY KEY AUTOINCREMENT, -- 交易编号 自动递增
  amount REAL NOT NULL, -- 消费金额精确到一分钱，输入整数也行
  currency TEXT DEFAULT 'CNY',  -- 货币类型，默认人民币
  merchant TEXT, -- 钱的流入地的名称，也就是商家的名称，沙县小吃之类的
  category TEXT, -- 所属分类名称（如：餐饮、网购）
  occurred_at TEXT NOT NULL, -- 消费发生的时间，UTC，格式固定为 YYYY-MM-DD HH:MM:SS.ffffff（位数统一，字符串比较即时间比较）
  created_at TEXT DEFAULT CURRENT_TIMESTAMP,   -- 记录录入时间（系统自动填）
  source TEXT NOT NULL, -- 拿来追溯的，接收文本，小票和用户输入
  raw_input TEXT, -- 原始输入（用户原文）比如我今天在沙县吃了十块钱饺子
  confidence REAL DEFAULT 1.00, -- 抽取置信度 0.00-1.00
  status TEXT DEFAULT 'confirmed', -- 状态-pending待确认，confirmed确认这里默认设置为确认
  direction TEXT NOT NULL DEFAULT 'expense', -- 账目方向：expense=支出，income=收入；老数据默认支出
  note TEXT
);

-- SQLite 的索引必须写在建表语句外面
CREATE INDEX IF NOT EXISTS ix_transactions_occurred ON transactions (occurred_at);
CREATE INDEX IF NOT EXISTS ix_transactions_category_occurred ON transactions (category, occurred_at);
CREATE INDEX IF NOT EXISTS ix_transactions_direction_occurred ON transactions (direction, occurred_at);


-- 消费类别：name 与 API 的 7 个中文枚举一致，keywords 供规则兜底使用。
CREATE TABLE IF NOT EXISTS categories (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  name TEXT NOT NULL, --  类品名称：餐饮网购之类
  parent_id INTEGER, --  父类id
  keywords TEXT  -- 分类关键词比如‘滴滴，地铁，公交’规则兜底用
);


-- 预算：月份 + 类别唯一，period 格式 YYYY-MM；
-- category 为空串表示整月总预算，threshold 是提醒阈值（0.8 即用掉 80% 提醒）。
CREATE TABLE IF NOT EXISTS budgets (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  category TEXT NOT NULL, -- 预算类别，具体到类别名
  period TEXT NOT NULL, -- 预算月份，格式YYYY-MM,一个月一条
  amount REAL NOT NULL, -- 预算额度，精确到一分钱
  threshold REAL DEFAULT 0.80, -- 提醒阈值0.00-1.00，这里0.8意味着你的钱花到80%会提醒（先设置80后面看看要不要改）
  UNIQUE (period, category) -- 对应原版的 unique key uq_budgets_period_category
);


-- 解析草稿：一句话或小票解析出的待确认字段；
-- 保存账目时读取 source 后删除该行，所以需要落库而不是放在进程内存里。
CREATE TABLE IF NOT EXISTS transaction_drafts (
  draft_id TEXT PRIMARY KEY,
  source TEXT NOT NULL,
  amount REAL, -- 允许为空
  merchant TEXT,
  occurred_at TEXT,
  category TEXT,
  confidence REAL NOT NULL DEFAULT 0.00,
  missing_fields TEXT NOT NULL DEFAULT '[]', -- SQLite 没有 json 类型，统一存 JSON 格式的字符串
  raw_text TEXT,
  direction TEXT NOT NULL DEFAULT 'expense', -- 草稿方向：expense=支出，income=收入
  created_at TEXT NOT NULL
);


-- 会话：智能助手的多轮上下文索引；
-- dify_conversation_id 只为兼容历史数据保留，当前后端只走 OpenAI 兼容接口，恒为 NULL。
CREATE TABLE IF NOT EXISTS chat_sessions (
  session_id TEXT PRIMARY KEY,
  dify_conversation_id TEXT,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);


-- 会话消息：一轮轮对话按 id 递增记录，前端刷新后按时间正序回放。
CREATE TABLE IF NOT EXISTS chat_messages (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  session_id TEXT NOT NULL,
  role TEXT NOT NULL,
  content TEXT NOT NULL,
  created_at TEXT NOT NULL
);

-- 索引外置
CREATE INDEX IF NOT EXISTS ix_chat_messages_session ON chat_messages (session_id, id);


-- AI 模型配置：单用户全局配置，全表只有 id=1 一行；
-- key_ciphertext 是 APP_SECRET 派生密钥加密后的密文，key_masked 只存掩码，明文不落库。
CREATE TABLE IF NOT EXISTS ai_settings (
  id INTEGER PRIMARY KEY,
  base_url TEXT,
  model TEXT,
  vision_model TEXT, -- 小票识别的视觉模型名，与文本模型相互独立
  key_ciphertext TEXT,
  key_masked TEXT,
  updated_at TEXT
);
