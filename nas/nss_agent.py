#!/usr/bin/env python3
"""兼容旧定时任务的入口；实际实现见 kuaiying.py。无云端推送或运营策略。"""
import sys

from kuaiying import main

if __name__ == "__main__":
    args = sys.argv[1:]
    unknown = [x for x in args if x not in ("--once",)]
    if unknown:
        raise SystemExit("旧配置入口已移除。请运行 python3 kuaiying.py ui 完成本机设置。")
    sys.argv = ["kuaiying.py", "run", "--once"]
    main()
