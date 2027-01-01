#!/usr/bin/env python3
"""算衡 Agent 幂等安装器。

为什么是 Python 而不是 install.sh
---------------------------------
安装器本质是"一堆文件系统操作 + 分支逻辑"，而这正是 shell 最容易写错、
最难测试的地方。用 Python 写有三个好处：

1. **可测**。它能在 CI 里以 ``--prefix`` 装到临时目录、以 ``--dry-run`` 只打印
   计划，因此每条分支都被真实执行过。一个没被跑过的安装脚本等于没有安装脚本。
2. **有类型和异常**。路径拼错、权限失败、tar 结构异常都能明确报错，而不是
   在 shell 里静默地继续往下跑。
3. **零额外依赖**。目标机是 NOI Linux，python3 必然存在 —— 与 Agent 同一个约束。

三个入口共用这一份逻辑
----------------------
::

    # 镜像预装（构建镜像时跑）。密钥用 algogauge-server bootstrap-key issue 签发，
    # 明文只显示一次 —— 拿到就写进镜像，别再落在别处
    sudo python3 install.py --server https://10.0.0.1:8443 \
        --bootstrap-key <43 字符的密钥> --user student

    # 离线包安装（考场无网）
    sudo python3 install.py --bundle ./algogauge-agent-0.1.0.tar.gz --server ... \
        --bootstrap-key <密钥>

    # 在线自举（网络可达）
    sudo python3 install.py --download-url https://10.0.0.1:8443/dist/algogauge-agent-0.1.0.tar.gz ...

**注册只有一条路**：镜像里那份 root 只读的统一密钥。它换来的是"一台还没有归属
的机器"，教师再用六位配对码把它绑到名单里的**人**（见 docs/reference/protocol.md §1）。

**幂等**是硬要求：重复执行结果一致。尤其是 —— **绝不覆盖已存在的 agent.ini**。
教师可能已经在里面改了扫描目录，安装器把它们冲掉是灾难性的。

本文件只是从源码目录直接跑的入口，实现在 ``syncoj_install/`` 包里。发给机器的单文件
``install.py`` 由 ``syncoj_install/pack.py`` 打出（服务端装机入口、发布产物、管理单元都用它）。
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from syncoj_install.cli import main  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(main())
