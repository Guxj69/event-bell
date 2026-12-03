# -*- coding: utf-8 -*-
"""文件门 + 工具白名单 端到端自测。

不碰正式实例：独立 state 目录 / 独立端口 / 独立互斥体 / 独立 inbox-outbox。
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time

KIT = r"E:\event-bell"
PY = sys.executable
BASE = os.path.join(tempfile.gettempdir(), "evt-door-test")
INBOX = os.path.join(BASE, "inbox")
OUTBOX = os.path.join(BASE, "outbox")
STATE = os.path.join(BASE, "state")
EVT = os.path.join(BASE, "events.json")
TOOLS = os.path.join(BASE, "tools.json")
LOG = os.path.join(BASE, "events.log")
PORT = 47999


def setup():
    if os.path.isdir(BASE):
        shutil.rmtree(BASE, ignore_errors=True)
    os.makedirs(INBOX)
    os.makedirs(OUTBOX)
    os.makedirs(STATE)
    rules = {
        "pollSec": 5,
        "rules": [
            {"id": "door-hash",
             "when": {"type": "file-appear", "dir": INBOX, "filter": "*.json"},
             "then": [{"type": "run-tool"}],
             "debounceSec": 1,
             "why": "测试：门开了按申请单执行工具"},
            {"id": "door-closed",
             "when": {"type": "file-appear", "dir": INBOX, "filter": "*.txt"},
             "then": [{"type": "log", "text": "文本门响了"}],
             "debounceSec": 1,
             "why": "测试：只认 .json 时 .txt 不该响"},
        ],
    }
    with open(EVT, "w", encoding="utf-8") as f:
        json.dump(rules, f, ensure_ascii=False, indent=2)
    tools = {"tools": [
        {"id": "hash", "exe": r"C:\Windows\System32\certutil.exe",
         "args": ["-hashfile"], "acceptsFile": True, "timeoutSec": 60},
        {"id": "nofile-tool", "exe": r"C:\Windows\System32\cmd.exe",
         "args": ["/c", "echo", "fixed"], "acceptsFile": False, "timeoutSec": 20},
    ]}
    with open(TOOLS, "w", encoding="utf-8") as f:
        json.dump(tools, f, ensure_ascii=False, indent=2)


def env():
    e = dict(os.environ)
    e.update({
        "OMB_EVENTS": EVT,
        "OMB_TOOLS": TOOLS,
        "OMB_INBOX": INBOX,
        "OMB_OUTBOX": OUTBOX,
        "EVT_STATE_DIR": STATE,
        "EVT_LOG": LOG,
        "OMB_EVT_API": str(PORT),
        "EVT_MUTEX": "Local\\EVT-DOOR-TEST",
    })
    return e


def wait_receipt(name, timeout=20):
    p = os.path.join(OUTBOX, name + ".result.json")
    end = time.time() + timeout
    while time.time() < end:
        if os.path.isfile(p):
            time.sleep(0.2)
            try:
                with open(p, encoding="utf-8") as f:
                    return json.load(f)
            except Exception:
                pass
        time.sleep(0.2)
    return None


def main():
    setup()
    target = os.path.join(BASE, "hello.txt")
    with open(target, "w", encoding="utf-8") as f:
        f.write("doorbell test\n")

    proc = subprocess.Popen([PY, "evt_watch.py", "--daemon"], cwd=KIT, env=env(),
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    print("测试进程 PID", proc.pid)
    time.sleep(5)

    results = {}

    # ① 正常申请：算指纹
    req = os.path.join(INBOX, "req-ok.json")
    with open(req, "w", encoding="utf-8") as f:
        json.dump({"tool": "hash", "file": target, "note": "自测"}, f)
    r = wait_receipt("req-ok", 25)
    results["① 已登记工具"] = r
    print("①", json.dumps(r, ensure_ascii=False)[:300] if r else "超时没回执")

    # ② 未登记工具：必须拒绝，但也要留回执
    req2 = os.path.join(INBOX, "req-bad.json")
    with open(req2, "w", encoding="utf-8") as f:
        json.dump({"tool": "format-disk", "file": target}, f)
    r2 = wait_receipt("req-bad", 15)
    results["② 未登记工具"] = r2
    print("②", json.dumps(r2, ensure_ascii=False)[:300] if r2 else "超时没回执")

    # ③ 工具不接受文件却给了文件：必须拒绝
    req3 = os.path.join(INBOX, "req-nofile.json")
    with open(req3, "w", encoding="utf-8") as f:
        json.dump({"tool": "nofile-tool", "file": target}, f)
    r3 = wait_receipt("req-nofile", 15)
    results["③ 不接受文件"] = r3
    print("③", json.dumps(r3, ensure_ascii=False)[:300] if r3 else "超时没回执")

    # ④ 过滤生效：.txt 不该触发 .json 门（也不该触发 .txt 门，因为它是新建在门开之前？）
    with open(os.path.join(INBOX, "note.txt"), "w", encoding="utf-8") as f:
        f.write("x")
    time.sleep(2.5)

    # ⑤ 文件不存在：拒绝
    req5 = os.path.join(INBOX, "req-nofile2.json")
    with open(req5, "w", encoding="utf-8") as f:
        json.dump({"tool": "hash", "file": os.path.join(BASE, "不存在.txt")}, f)
    r5 = wait_receipt("req-nofile2", 15)
    results["⑤ 文件不存在"] = r5
    print("⑤", json.dumps(r5, ensure_ascii=False)[:300] if r5 else "超时没回执")

    proc.terminate()
    try:
        proc.wait(5)
    except Exception:
        proc.kill()

    print("\n===== 判定 =====")
    print("① 成功且回执有 out：", bool(r and r.get("ok")))
    print("② 被拒且写明未登记：", bool(r2 and not r2.get("ok")
                                    and "未登记" in str(r2.get("error"))))
    print("③ 被拒且写明不接受：", bool(r3 and not r3.get("ok")
                                    and "不接受" in str(r3.get("error"))))
    print("⑤ 被拒且写明文件不存在：", bool(r5 and not r5.get("ok")
                                        and "不存在" in str(r5.get("error"))))
    print("\n===== 日志 =====")
    try:
        with open(LOG, encoding="utf-8") as f:
            print(f.read()[-2500:])
    except Exception as e:
        print("日志读不到", e)


if __name__ == "__main__":
    main()
