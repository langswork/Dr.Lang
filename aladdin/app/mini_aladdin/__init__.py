"""Mini-Aladdin:A股 AI 科技股投资分析与决策辅助系统。

输出仅供量化研究参考,不构成投资建议。
"""

import socket

# akshare 内部 requests 不传 timeout,目标站点 TCP 连通但 TLS 握手挂起时会无限期阻塞。
# 2026-09-17 实测:流水线线程在 SSL 握手 read 上卡死 40+ 分钟,期间占着 SQLite 写锁,
# 把 /risk 页等所有写方全部拖成 "database is locked"。
# 设全局 socket 默认超时:挂起的调用 60 秒内抛异常,被各模块已有的"单票失败不阻断"
# 降级逻辑接住。显式传了 timeout 的调用(deepseek/巨潮)不受影响。
socket.setdefaulttimeout(60)

__version__ = "0.2.0"

DISCLAIMER = "本系统输出为量化研究参考,不构成投资建议"
