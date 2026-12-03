# -*- coding: utf-8 -*-
"""测当前 WMI 临时事件订阅能同时挂几个（用来验证配额改大有没有生效）。

用法：
    python wmi_quota_probe.py          # 默认最多试 40 个
    python wmi_quota_probe.py 20       # 只试 20 个

说明：
    WITHIN n 的查询在 WMI 内部是"轮询指令"，每条要占一份轮询内存。
    撞到额度时报 0x8004106C（配额违规），也就是这里打印的失败点。

    别把上限设太大：每个 WITHIN 1 的订阅每秒都要扫一遍进程表，
    挂到几十个就会把 WMI 自己拖慢，测起来越来越久。40 个足够证明"变大了"。

    输出故意用英文：这个脚本被 .ps1 通过管道调用，中文经管道会变乱码。
"""
import sys

import pythoncom
import win32com.client

Q = ("SELECT * FROM __InstanceCreationEvent WITHIN 1 "
     "WHERE TargetInstance ISA 'Win32_Process' AND TargetInstance.Name='zzz-nope.exe'")


def main(limit=40):
    pythoncom.CoInitialize()
    loc = win32com.client.Dispatch("WbemScripting.SWbemLocator")
    svc = loc.ConnectServer(".", "root\\cimv2")
    ok = []
    hit = None
    for i in range(1, limit + 1):
        try:
            ok.append(svc.ExecNotificationQuery(Q))
            if i % 5 == 0:                  # 打点，免得看起来像卡死
                print("  ...attached %d" % i, flush=True)
        except Exception as e:
            hit = (i, str(e)[:130])
            break
    for s in ok:                            # 立刻还回去，别把额度占着
        try:
            s.Cancel()
        except Exception:
            pass
    if hit:
        print("MAX=%d (failed at #%d)" % (len(ok), hit[0]))
    else:
        print("MAX>=%d (no failure up to %d)" % (len(ok), limit))
    return len(ok)


if __name__ == "__main__":
    main(int(sys.argv[1]) if len(sys.argv) > 1 else 40)
