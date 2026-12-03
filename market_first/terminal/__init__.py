"""DECEMBER TRIAL V1.0 统一工作终端（隔离试用，非生产部署）。

把 Market-First 已开发的发现（正式池）→备料（S4-1 briefs）
→复核（S4-2 brief_review）→窗口（S3 windows）能力整合为一个
入口。纪律：

- 生产三库只读：正式池经 SQLite Backup API 取副本，行情包
  恒传 use_cache=False，sim.db 只经既有只读回退路径。
- 备料/窗口/复核全部落在试用工作副本（trial_runtime/），
  决策/追踪/运行记录落在试用侧独立库，与正式 Forward、模拟
  成交、真实成交分开统计、分开标注。
- 评分只复用既有 PROPOSAL 实现（mf-classify-1.0 /
  mf-review-1.1 / mf-window-1.0），界面与档案一律标注
  PROPOSAL/研究方案；不产生买卖指令、不下单。
- clean 仅表示「落字与重算一致」；judge 未登记恒
  NOT_EVALUABLE；缺失显示缺失，不以 0 冒充。
"""

TERMINAL_VERSION = "mf-terminal-0.1-dec-trial-v1"
