"""统一启动入口 —— 本地与公网发布共用。

为什么不用 ``uvicorn src.api.main:app --port 8000``：

  * 公网发布的沙箱**只注入 ``PORT`` 这一个环境变量**，不给命令行参数。
    原命令写死 8000，到了沙箱起在错误端口上 → 平台探测不到 → 判定启动失败。
  * 沙箱要求绑 ``0.0.0.0``（不能是 127.0.0.1），否则外部反代连不上。

所以入口只管一件事：**把监听地址从环境变量取出来**（缺省仍回落到
8000 / 0.0.0.0，和以前本地跑法完全一致），再交给 uvicorn。

用法：
    python server.py            # 本地
    PORT=xxxxx python server.py # 沙箱/容器
"""

from __future__ import annotations

import os

import uvicorn

if __name__ == "__main__":
    host = os.environ.get("HOST", "0.0.0.0")
    port = int(os.environ.get("PORT", "8000"))
    uvicorn.run(
        "src.api.main:app",
        host=host,
        port=port,
        log_level=os.environ.get("LOG_LEVEL", "info"),
        reload=False,  # 生产/沙箱都不开热重载：它需要文件监听，且会拉两个进程
    )
