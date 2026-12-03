# -*- coding: utf-8 -*-
"""事件触发器：某个程序一启动 / 一退出，就去做约定的事。

为什么要有它（2026-12-03 老板的两句话）：
  「就象在门上挂了一个铃，门一开，铃就响。」
  「事先知道哪个程序发生运行，事先绑定这个程序与程序一起运行的触发器。」

它和轮询的区别，就是"门铃"和"隔一会儿去推一下门"的区别：
  - 轮询：不知道什么时候会发生，只能每 N 秒问一遍 —— 慢的等满周期，快的白问。
  - 本文件：向 Windows 订阅"有新进程了 / 有进程退了"，然后**阻塞等待**。
    等待期间 CPU 接近 0（进程挂在系统调用上，不是在转圈）。

三条设计取舍：
  1. **不改别人的程序**。靠 Windows 自己的进程通知（WMI __InstanceCreationEvent /
     __InstanceDeletionEvent），不往 OMB 的 app.asar 里塞东西 —— 那样一升级就没了。
  2. **不需要开机自启**。它自己登记在 services.json，跟着 OMB 起来；OMB 一起它就在岗。
  3. **失败只记日志**。任何一条规则出错都不许把监听搞停，更不许拦 OMB。

用法（★ = 常用）：
  ★ python evt_watch.py --daemon            常驻（无窗口；可交给启动器拉起）
  ★ python evt_watch.py --open              在浏览器里打开界面（改规则最直观）
  ★ python evt_watch.py --list [--json]     看现有规则（--json 便于程序解析）
  ★ python evt_watch.py --bind X.exe        挂一盏铃：X.exe 一启动 → 叫醒守护
      --bind X.exe --act launch --exe 路径   → 改成一启动就把那个程序拉起来（最常用）
      --bind X.exe --act run --cmd "命令"    → 改成跑一条完整命令（高级）
      --bind X.exe --stop-event --act log    → 改成退出时记一笔
      --bind node.exe --cmdline freellmapi   → 只认命令行含该词的（多实例进程必填）
      --bind-bat "路径\\xxx.cmd"             → 盯批处理（自动换成 cmd.exe + 文件名）
  ★ python evt_watch.py --rm RULE_ID        删一盏铃
    python evt_watch.py --try RULE_ID       试跑（执行动作，不用真等事件）
    python evt_watch.py --status            状态：规则几条、模式、最近触发
    python evt_watch.py --stop / --restart  停 / 重启常驻进程
    python evt_watch.py --check             只检查规则表写对了没有
    python evt_watch.py --selftest          自测：起个子进程看能不能抓到
    python evt_watch.py --watch NAME        临时盯一个 exe（不写规则，调试用）

HTTP（只听 127.0.0.1）：
    GET  /              可视化界面（evt_ui.html）
    GET  /health        报活
    GET  /api/rules     整张规则表
    GET  /api/procs     在跑的进程名（旧接口，仍保留）
    GET  /api/apps      可启动的程序索引（名字+完整路径），给"选程序"用
    GET  /api/fs        列目录（只读），给"浏览磁盘"用
    POST /api/save      整表保存 → 立刻生效
    POST /api/try       试跑
    GET  /reload        重读磁盘上的规则表
"""
import argparse
import fnmatch
import json
import os
import socket
import struct
import subprocess
import sys
import threading
import time
import traceback

KIT = os.path.dirname(os.path.abspath(__file__))
# 数据放在哪：默认跟脚本同目录（这样拷到任何机器都能直接跑）。
# 本机历史原因把心跳/停止标志放在 ~/.openmausbot，所以两处都兼容：
#   有 EVT_STATE_DIR   → 用它
#   没有但 ~/.openmausbot 存在 → 用它（本机现状，行为不变）
#   都没有             → 用脚本目录
_STATE_DIR = (os.environ.get("EVT_STATE_DIR")
              or (os.path.expanduser("~/.openmausbot")
                  if os.path.isdir(os.path.expanduser("~/.openmausbot")) else KIT))
OMB = _STATE_DIR
EVT = os.environ.get("OMB_EVENTS") or os.path.join(KIT, "events.json")
TOOLS = os.environ.get("OMB_TOOLS") or os.path.join(KIT, "tools.json")
# 第二类（AI 无权限时替它动手）的"信箱"：AI 往 INBOX 里丢一张申请单 = 开门，
# 触发器查白名单后执行，再把回执写进 OUTBOX。AI 全程只需要文件读写权限。
INBOX = os.environ.get("OMB_INBOX") or os.path.join(KIT, "inbox")
OUTBOX = os.environ.get("OMB_OUTBOX") or os.path.join(KIT, "outbox")
LOG = os.environ.get("EVT_LOG") or os.path.join(KIT, "logs", "events.log")
HB = os.path.join(_STATE_DIR, ".evt-watch.heartbeat")
STOP = os.path.join(_STATE_DIR, ".evt-watch.stop")
STATE = os.path.join(_STATE_DIR, ".evt-watch.state.json")
UI = os.path.join(KIT, "evt_ui.html")         # 可视化界面（单文件，无外网依赖）
MUTEX = os.environ.get("EVT_MUTEX") or "Local\\OMB-Evt-Watch"
API_PORT = int(os.environ.get("OMB_EVT_API") or 47323)
GUARD_PORT = int(os.environ.get("OMB_GUARD_API") or 47322)
WMI_TIMEOUT_MS = 60000          # 等事件的最长时间；到点没事件就继续等（说明一切正常）
DETACHED = 0x00000008 | 0x00000200
BREAKAWAY = 0x01000000

_START = {"at": None, "ts": 0.0}
_RECENT = []                    # 最近 20 次触发，给 /health 看
_LOCK = threading.Lock()


def log(msg):
    line = "%s  %s" % (time.strftime("%Y-%m-%d %H:%M:%S"), msg)
    try:
        os.makedirs(os.path.dirname(LOG), exist_ok=True)
        with open(LOG, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:
        pass


def _pyw():
    """挑一个 pythonw 来跑子进程。优先当前解释器改后缀。"""
    exe = sys.executable or ""
    if exe.lower().endswith("python.exe"):
        cand = exe[:-len("python.exe")] + "pythonw.exe"
        if os.path.exists(cand):
            return cand
    if exe.lower().endswith("pythonw.exe"):
        return exe
    return exe


def load_rules():
    """读规则表。坏一条不影响别的条；坏到没法读就返回空表（不崩）。"""
    try:
        with open(EVT, encoding="utf-8") as f:
            cfg = json.load(f)
    except Exception as e:
        log("规则表读不了：%r（监听会空转，但不影响系统）" % (e,))
        return []
    # 顶层 pollSec：只在降级到轮询时用到。默认 5 秒。
    # 为什么不一秒一次：一秒一次肉眼看不见收益（人不会在 1 秒内察觉），却让 CPU 一直有小动作，
    # 360 也更容易盯上"频繁扫进程表"的程序。5 秒是"够快且不吵"的折中。
    try:
        _ps = float(cfg.get("pollSec") or 0)
        if 1.0 <= _ps <= 600:
            _MODE["poll_sec"] = _ps
    except Exception:
        pass
    out = []
    for i, r in enumerate(cfg.get("rules") or []):
        if not isinstance(r, dict):
            continue
        w = r.get("when") or {}
        typ = str(w.get("type") or "").strip()
        name = str(w.get("name") or "").strip()
        if typ in ("process-start", "process-stop"):
            if not name:
                log("第 %d 条规则缺 when.name（哪个程序），跳过" % (i + 1))
                continue
            names = [x.strip().lower() for x in name.split("|") if x.strip()]
        elif typ == "file-appear":
            # 文件门不看进程名，看目录。dir 缺失就是坏规则。
            if not str(w.get("dir") or "").strip():
                log("第 %d 条文件门缺 when.dir（要盯哪个目录），跳过" % (i + 1))
                continue
            names = []
        else:
            log("第 %d 条 when.type 不认识（%s），跳过" % (i + 1, typ or "空"))
            continue
        acts = r.get("then") or []
        if not isinstance(acts, list) or not acts:
            log("规则 %s 没有 then 动作，跳过" % (r.get("id") or i + 1))
            continue
        out.append({
            "id": str(r.get("id") or ("rule-%d" % (i + 1))),
            "type": typ,
            "when": w,
            "names": names,
            "cmdlineHas": (str(w.get("cmdlineHas") or "").strip().lower() or None),
            "then": acts,
            "debounce": float(r.get("debounceSec") or 30),
            "fireOnStart": bool(w.get("fireOnStart") or r.get("fireOnStart")),
            "why": r.get("why") or "",
        })
    return out


# ------------------------------------------------------------------ 动作
def _fill(cmd):
    pyw = _pyw()
    return [str(x).replace("{pyw}", pyw).replace("{here}", KIT) for x in cmd]


def poke_guard(who="evt"):
    try:
        s = socket.create_connection(("127.0.0.1", GUARD_PORT), 1.5)
        try:
            s.sendall(("GET /poke?who=%s HTTP/1.0\r\nHost: 127.0.0.1\r\n\r\n"
                       % who).encode("utf-8"))
            s.recv(160)
        finally:
            s.close()
        return True
    except OSError:
        return False


# ------------------------------------------- 工具白名单（替 AI 动手的第二类"铃"）
# 老板的比喻：「把另一个 AI 无法接触的铃挂在门上，AI 把门开，铃就跟着响。」
#   门 = AI 碰得到的东西（往 inbox 丢一张申请单）
#   铃 = 本程序（AI 碰不到它的执行权限）
# 所以在设计上必须满足三条：
#   1. AI 只能说"用哪个工具、处理哪个文件"，绝不能说"执行什么命令"（工具在 tools.json 里登记）。
#   2. 未登记的一律拒绝，拒绝也记日志（这是审计，不是报错）。
#   3. 走列表传参（不带 shell），路径再做一次纵深检查。
def load_tools():
    try:
        with open(TOOLS, encoding="utf-8") as f:
            d = json.load(f)
    except FileNotFoundError:
        return []
    except Exception:
        log("工具白名单读不了：%s" % traceback.format_exc(limit=1).replace("\n", " "))
        return []
    ts = d.get("tools") if isinstance(d, dict) else d
    out = []
    for t in (ts or []):
        if isinstance(t, dict) and str(t.get("id") or "").strip() and str(t.get("exe") or "").strip():
            out.append(t)
    return out


def find_tool(tid):
    for t in load_tools():
        if str(t.get("id")) == str(tid):
            return t
    return None


_BAD_PATH_CHARS = set("&|<>^%\"'`\n\r\t")


def _safe_file_arg(p):
    """校验申请单里的文件：必须是已存在的绝对路径普通文件。

    本来就用列表起进程（没有 shell 参与），这里再挡一次是纵深防御 ——
    将来谁把代码改成 shell=True，也不至于被拼进命令。
    """
    s = str(p or "").strip().strip('"')
    if not s:
        return None, "没给文件"
    if any(c in _BAD_PATH_CHARS for c in s):
        return None, "路径里含可疑字符"
    if not os.path.isabs(s):
        return None, "要给绝对路径"
    if not os.path.isfile(s):
        return None, "文件不存在"
    return os.path.normpath(s), None


def _write_receipt(name, payload):
    """把回执写进 outbox。AI 读它就知道"办成了没、输出是什么"。"""
    if not name:
        return
    try:
        os.makedirs(OUTBOX, exist_ok=True)
        base = str(name)
        if base.lower().endswith(".json"):
            base = base[:-5]
        dst = os.path.join(OUTBOX, base + ".result.json")
        tmp = dst + ".tmp"
        payload = dict(payload, at=time.strftime("%Y-%m-%d %H:%M:%S"))
        with open(tmp, "w", encoding="utf-8", newline="\n") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
            f.write("\n")
        os.replace(tmp, dst)
    except Exception:
        log("写回执失败：%s" % traceback.format_exc(limit=1).replace("\n", " "))


def _dec(b):
    """把子进程输出解成字符串。Windows 上的老程序（certutil 之类）多半吐 GBK，
    直接按 utf-8 解会变乱码 —— 回执是给 AI 读的，乱码等于没写。"""
    if not b:
        return ""
    for enc in ("utf-8", "gbk"):
        try:
            return b.decode(enc)
        except Exception:
            continue
    return b.decode("utf-8", "replace")


def run_tool(rule_id, tool_id, ev):
    """按白名单执行一个工具。ev 里有 file 就当成"要处理的文件"，有 name 就写回执。"""
    ev = ev or {}
    name = ev.get("name") or ""
    tid = str(tool_id or "").strip()
    t = find_tool(tid)
    if not t:
        log("[%s] 拒绝：工具 %r 没登记（AI 只能调已登记的）" % (rule_id, tid))
        _write_receipt(name, {"ok": False, "tool": tid, "error": "工具未登记在 tools.json"})
        return False
    exe = str(t.get("exe") or "").replace("{here}", KIT).strip().strip('"')
    exe = os.path.expandvars(exe)
    if not os.path.isfile(exe):
        log("[%s] 拒绝：工具 %s 的程序不存在：%s" % (rule_id, tid, exe))
        _write_receipt(name, {"ok": False, "tool": tid, "error": "程序不存在：" + exe})
        return False
    argv = [exe] + [str(x).replace("{here}", KIT) for x in (t.get("args") or [])]
    f = ev.get("file")
    if f:
        if not t.get("acceptsFile"):
            log("[%s] 拒绝：工具 %s 不接受文件参数，但申请单里给了 file" % (rule_id, tid))
            _write_receipt(name, {"ok": False, "tool": tid, "error": "该工具不接受文件参数"})
            return False
        p, why = _safe_file_arg(f)
        if why:
            log("[%s] 拒绝：文件不合法（%s）：%r" % (rule_id, why, f))
            _write_receipt(name, {"ok": False, "tool": tid, "error": "文件不合法：" + why})
            return False
        argv.append(p)
    try:
        timeout = min(600, max(5, int(t.get("timeoutSec") or 120)))
    except Exception:
        timeout = 120
    cwd = str(t.get("cwd") or "").replace("{here}", KIT) or (os.path.dirname(exe) or KIT)
    log("[%s] 执行工具 %s：%s" % (rule_id, tid, " ".join(argv)))
    try:
        r = subprocess.run(argv, cwd=cwd, stdin=subprocess.DEVNULL,
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                           timeout=timeout)
        out = _dec(r.stdout)[-4000:]
        err = _dec(r.stderr)[-2000:]
        ok = r.returncode == 0
        log("[%s] 工具 %s %s（退出码 %s）"
            % (rule_id, tid, "完成" if ok else "失败", r.returncode))
        _write_receipt(name, {"ok": ok, "tool": tid, "code": r.returncode,
                              "argv": argv, "out": out, "err": err})
        return ok
    except subprocess.TimeoutExpired:
        log("[%s] 工具 %s 超时（%d 秒），已放弃" % (rule_id, tid, timeout))
        _write_receipt(name, {"ok": False, "tool": tid, "error": "超时 %d 秒" % timeout})
        return False
    except Exception:
        log("[%s] 工具 %s 起不来：%s"
            % (rule_id, tid, traceback.format_exc(limit=1).replace("\n", " ")))
        _write_receipt(name, {"ok": False, "tool": tid,
                              "error": traceback.format_exc(limit=1).replace("\n", " ")})
        return False


def _read_request(path):
    """读 AI 丢进来的申请单。给了内容就读 JSON，没给就当"文件名即工具名"。"""
    d = {}
    try:
        if os.path.getsize(path) <= 65536:
            with open(path, encoding="utf-8", errors="replace") as f:
                raw = f.read().strip()
            if raw.startswith("{"):
                d = json.loads(raw)
    except Exception:
        d = {}
    if not isinstance(d, dict):
        d = {}
    return d


def run_action(a, rule_id, ev):
    """执行一个动作。任何异常都只记日志 —— 监听不能因为一条动作挂了就停。"""
    if not isinstance(a, dict):
        return
    typ = str(a.get("type") or "").strip()
    if typ == "run":
        cmd = a.get("cmd") or []
        if not cmd:
            log("[%s] run 动作没写 cmd，跳过" % rule_id)
            return
        cmd = _fill(cmd)
        cwd = str(a.get("cwd") or KIT).replace("{here}", KIT)
        try:
            kw = dict(cwd=cwd, close_fds=True, stdin=subprocess.DEVNULL,
                      stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            try:
                subprocess.Popen(cmd, creationflags=DETACHED | BREAKAWAY, **kw)
            except OSError:
                subprocess.Popen(cmd, creationflags=DETACHED, **kw)
            log("[%s] 已执行：%s" % (rule_id, " ".join(cmd)))
        except Exception:
            log("[%s] 执行失败：%s" % (rule_id, traceback.format_exc(limit=1).replace("\n", " ")))
    elif typ == "launch":
        # 只管"哪个程序"，不管命令行 —— 老板的说法：把可执行文件找出来，程序自己启动它。
        exe = str(a.get("exe") or "").strip().strip('"')
        if not exe:
            log("[%s] launch 动作没写 exe，跳过" % rule_id)
            return
        exe = exe.replace("{here}", KIT)
        argv = [exe]
        raw_args = a.get("args")
        if isinstance(raw_args, (list, tuple)):
            argv += [str(x) for x in raw_args]
        elif isinstance(raw_args, str) and raw_args.strip():
            try:
                import shlex
                argv += shlex.split(raw_args.strip())
            except Exception:
                argv.append(raw_args.strip())
        # 工作目录默认取 exe 所在目录：很多程序要靠自己目录里的 dll / 配置
        cwd = str(a.get("cwd") or "").replace("{here}", KIT) or (os.path.dirname(exe) or KIT)
        try:
            kw = dict(cwd=cwd, close_fds=True, stdin=subprocess.DEVNULL,
                      stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            try:
                subprocess.Popen(argv, creationflags=DETACHED | BREAKAWAY, **kw)
            except OSError:
                subprocess.Popen(argv, creationflags=DETACHED, **kw)
            log("[%s] 已启动程序：%s" % (rule_id, " ".join(argv)))
        except Exception:
            log("[%s] 启动失败：%s" % (rule_id, traceback.format_exc(limit=1).replace("\n", " ")))
    elif typ == "run-tool":
        # 工具可能在跑几十秒，不能占着事件线程 —— 丢到子线程去，铃响完就继续听下一声。
        # 工具从哪来：优先看申请单里的 tool 字段（一扇总门分派多种工具），
        # 规则里写死的 tool 作兜底。两边都空就是坏规则。
        tid = str((ev or {}).get("tool") or a.get("tool") or "").strip()
        if not tid:
            log("[%s] run-tool 既没写 tool 又没在申请单里给 tool，跳过" % rule_id)
            return
        threading.Thread(target=run_tool, args=(rule_id, tid, ev), daemon=True,
                         name="tool-" + tid).start()
    elif typ == "reply":
        # 只回一句话（适合"门开了但不需要真干活"的场景，比如确认收到）
        _write_receipt((ev or {}).get("name"), {
            "ok": True,
            "text": str(a.get("text") or "").replace("{file}", str((ev or {}).get("file") or "")),
        })
        log("[%s] 已回执" % rule_id)
    elif typ == "poke-guard":
        ok = poke_guard(str(a.get("who") or rule_id))
        log("[%s] 叫醒守护：%s" % (rule_id, "已收到" if ok else "没回应（守护没在跑）"))
    elif typ == "log":
        log("[%s] %s" % (rule_id, a.get("text") or "(空)"))
    else:
        log("[%s] 不认识的动作类型 %r，跳过" % (rule_id, typ))


# ------------------------------------------------------------------ 监听
def _matches(rule, name, cmdline):
    """这条规则认不认这个进程。name 必须中一个；写了 cmdlineHas 就还得含那个串。

    统一收 (name, cmdline) 两个字符串，不依赖具体来源（WMI 实例 / psutil / 手填），
    这样"事件模式"和"轮询模式"能共用一套匹配逻辑。
    """
    if str(name or "").lower() not in rule["names"]:
        return False
    need = rule["cmdlineHas"]
    if need and need not in str(cmdline or "").lower():
        return False
    return True


_LAST = {}          # rule_id -> 上次触发时间（去抖）


def _fire(rule, name, pid, kind, force=False, ev=None, once_per=None):
    now = time.time()
    # 去抖的键：进程事件按规则算（同名程序反复启停要压住）；
    # 文件门按「规则+文件名」算 —— 一次丢 10 个文件进来，10 个都该响。
    key = rule["id"] if once_per is None else rule["id"] + "\x00" + str(once_per)
    with _LOCK:
        last = _LAST.get(key, 0.0)
        if not force and now - last < rule["debounce"]:
            return
        _LAST[key] = now
    log("[%s] 触发（%s）：%s%s"
        % (rule["id"], kind, name, (" PID=%s" % pid) if pid else ""))
    with _LOCK:
        _RECENT.append({"rule": rule["id"], "name": str(name), "pid": str(pid),
                        "at": time.strftime("%Y-%m-%d %H:%M:%S")})
        del _RECENT[:-20]
    for a in rule["then"]:
        try:
            run_action(a, rule["id"], ev)
        except Exception:
            log("[%s] 动作异常：%s" % (rule["id"], traceback.format_exc(limit=1).replace("\n", " ")))
    _beat()


# 订阅是稀缺资源：WMI 对单用户的并发订阅有配额，超了直接抛"配额违规"
# （-2147217300）。所以**同类型的所有规则共用一个订阅**（用 OR 拼 name），
# 全进程最多 2 个订阅；重载时先把旧订阅 Cancel 掉再建新的，绝不累积。
_SUBS = {"process-start": None, "process-stop": None}
_GEN = {"v": 0}
# 两种模式：wmi（真事件，CPU≈0）/ poll（默认 5 秒枚举一次，约 10 毫秒/次）。
# 为什么要有 poll：WMI 对单用户的**并发异步订阅**有配额，默认只够挂 8~9 个，
# 第 10 个就报"配额违规" -2147217300（0x8004106C）。
#
#   真正的旋钮**不是**注册表 `HKLM\SOFTWARE\Microsoft\WBEM\CIMOM` 里的
#   `Max Async Result Queue Size`（那个管异步结果队列，默认 1，改了没用，实测过）。
#   是 root 命名空间的 `__ArbitratorConfiguration`：
#       PollingMemoryPerUser = 5,000,000（5 MB）   ← 卡的就是它
#   而 WITHIN n 的查询在 WMI 内部按"轮询指令"跑，每条订阅约吃 0.7 MB，
#   5 MB ÷ 0.7 ≈ 7，加上残留正好 8~9 个。
#   把 PerUser 提到 50 MB / Total 提到 500 MB → 实测可挂 79 个，且**热生效**（不用重启服务）。
#   现成脚本：fix-kit\set-wmi-quota.cmd（双击提权，自动备份 + 改 + 自测）。
#
# 但 8~9 个本来就够：真正"挂很多铃"靠的是**一份订阅匹配很多条规则**，不是很多份订阅。
# 历史上订阅泄漏过（旧版一规则一订阅、reload 不 Cancel），把额度全占满 → 一订阅都建不起来。
# 现在版本已修（按 kind 各一份 + reload 先 Cancel）。万一还是抢不到，就降级轮询，功能不少。
# 间隔可在 events.json 顶层用 pollSec 改；降级时只多花约 1% CPU / 5 秒。
_MODE = {"using": "wmi", "poll_sec": 5.0}


def _switch_to_poll(reason=""):
    if _MODE["using"] == "poll":
        return
    _MODE["using"] = "poll"
    log("切换为轮询模式（每 %.0f 秒枚举一次进程）：%s" % (_MODE["poll_sec"], reason))
    threading.Thread(target=_poll_worker, args=(_GEN["v"],), daemon=True,
                     name="poll").start()


def _cmdline_of(pid):
    try:
        import psutil
        return " ".join(psutil.Process(pid).cmdline())
    except Exception:
        return ""


def _dispatch(kind, name, pid):
    """轮询模式下的分派：把一条"进程变了"的消息发给匹配的规则。"""
    cl = ""
    if kind == "process-start":
        # 只有真有规则要看命令行时才去取（每取一次约 1 毫秒）
        low = str(name or "").lower()
        if any(r["cmdlineHas"] for r in _RULES
               if r["type"] == kind and low in r["names"]):
            cl = _cmdline_of(pid)
    for r in list(_RULES):
        if r["type"] != kind:
            continue
        if _matches(r, name, cl):
            _fire(r, name, pid, kind + "/poll")


def _try_wmi_again():
    """轮询模式下，隔一会儿试着把 WMI 订阅抢回来。抢到就切回事件模式。

    为什么必须有这个：配额违规多是**历史泄漏**（反复重启 / 进程被杀，WMI 还没来得及
    回收旧订阅），不是永久的。旧版一旦降级就永久轮询，等于"一次倒霉，永久变慢"，
    而且短命进程会漏（实测：轮询 5 秒，`where.exe` 这种几十毫秒的必然抓不到）。
    所以这里做一次试探：建一个空规则订阅，成了就说明额度回来了。

    试探失败不算错，本来就可能是满的 —— 不打日志刷屏，继续轮询。
    """
    if _MODE["using"] != "poll":
        return False
    import pythoncom
    import win32com.client
    ok = False
    pythoncom.CoInitialize()
    try:
        loc = win32com.client.Dispatch("WbemScripting.SWbemLocator")
        svc = loc.ConnectServer(".", "root\\cimv2")
        probe = svc.ExecNotificationQuery(
            "SELECT * FROM __InstanceCreationEvent WITHIN 1 "
            "WHERE TargetInstance ISA 'Win32_Process' "
            "AND TargetInstance.Name='zz-no-such-probe.exe'")
        ok = True
        try:
            probe.Cancel()
        except Exception:
            pass
    except Exception:
        ok = False
    finally:
        try:
            pythoncom.CoUninitialize()
        except Exception:
            pass
    if not ok:
        return False
    _MODE["using"] = "wmi"
    _GEN["v"] += 1
    gen = _GEN["v"]
    for kind in ("process-start", "process-stop"):
        if _names_of(kind):
            threading.Thread(target=_sub_worker, args=(kind, gen), daemon=True,
                             name="sub-" + kind).start()
    log("WMI 订阅额度回来了，从轮询切回事件模式（这期间漏掉的短命进程不再漏）")
    return True


def _poll_worker(gen):
    """轮询模式：每隔 poll_sec（默认 5 秒）枚举一次进程表，比对出"新来的"和"走了的"。

    pid+name 一次约 10 毫秒（349 个进程），5 秒一次 ≈ 0.2% 单核，基本看不出来。
    拿命令行是贵操作（160 毫秒全表），所以只在"名字命中了要看命令行"时才单独取。

    每 5 分钟试一次能不能抢回 WMI（`_try_wmi_again`）；抢到就自己收工，把班交回去。
    """
    import psutil
    prev = {}
    try:
        for p in psutil.process_iter(["pid", "name"]):
            prev[p.info["pid"]] = str(p.info.get("name") or "")
    except Exception:
        pass
    next_probe = time.time() + 60          # 头一次早点试（泄漏通常一两分钟就回收）
    while not os.path.exists(STOP) and _GEN["v"] == gen:
        time.sleep(_MODE["poll_sec"])
        if _GEN["v"] != gen:
            return                              # 有人已经换代了，这轮别抢
        if time.time() >= next_probe:
            next_probe = time.time() + 300
            try:
                if _try_wmi_again():
                    return                      # 切回事件模式了，轮询线程收工
            except Exception:
                pass
        try:
            cur = {}
            for p in psutil.process_iter(["pid", "name"]):
                cur[p.info["pid"]] = str(p.info.get("name") or "")
        except Exception as e:
            log("枚举进程失败：%s" % str(e)[:80])
            continue
        for pid, nm in cur.items():
            if pid not in prev:
                _dispatch("process-start", nm, pid)
        for pid, nm in prev.items():
            if pid not in cur:
                _dispatch("process-stop", nm, pid)   # 用上一轮记的名字，进程已经没了
        prev = cur


# ------------------------------------------------------- 文件门（第三类门类，不占 WMI 额度）
def _parse_dir_changes(buf, n):
    """把 ReadDirectoryChangesW 返回的裸 buffer 拆成 [(动作, 文件名)]。

    格式是 FILE_NOTIFY_INFORMATION 链：前 4 字节"下一条的偏移"，接着 4 字节动作，
    接着 4 字节文件名长度（字节数），再接着 UTF-16LE 的文件名。
    """
    out = []
    off = 0
    while off + 12 <= n:
        try:
            nxt, act, fnlen = struct.unpack_from("III", buf, off)
        except Exception:
            break
        if fnlen < 0 or off + 12 + fnlen > n:
            break
        out.append((act, bytes(buf[off + 12: off + 12 + fnlen]).decode("utf-16-le", "ignore")))
        if not nxt:
            break
        off += nxt
    return out


def _wait_stable(path, sec):
    """文件刚出现时往往还在写；等大小连续两次一样，才算写完。

    不等这一步，读到的是半截 JSON —— 然后判成"没有 tool 字段"，白响一次。
    """
    end = time.time() + sec
    last = -1
    while time.time() < end:
        try:
            s = os.path.getsize(path)
        except OSError:
            return
        if s == last:
            return
        last = s
        time.sleep(0.15)


def _file_worker(rule, gen):
    """盯一个目录：有新文件落进来就触发。

    为什么不用 WMI 的 CIM_DataFile 事件：那个要按路径/扩展名订阅，一多就吃额度，
    而且对"写完立刻改名"的文件不灵。ReadDirectoryChangesW 是系统的目录通知，
    **一个句柄一个目录，完全不吃 WMI 配额**，等待期间 CPU ≈ 0。
    这正是"多开几道门"最省的路子：想开多少道文件门都行。
    """
    import pywintypes
    import win32con
    import win32event
    import win32file

    w = rule["when"]
    dirpath = str(w.get("dir") or "").replace("{here}", KIT)
    filt = str(w.get("filter") or "*")
    if not dirpath or not os.path.isdir(dirpath):
        log("[%s] 文件门：目录不存在，跳过：%r" % (rule["id"], dirpath))
        return
    flags = (win32con.FILE_NOTIFY_CHANGE_FILE_NAME
             | win32con.FILE_NOTIFY_CHANGE_LAST_WRITE
             | win32con.FILE_NOTIFY_CHANGE_SIZE)
    handle = None
    ov = None
    buf = win32file.AllocateReadBuffer(64 * 1024)
    while not os.path.exists(STOP) and _GEN["v"] == gen:
        try:
            if handle is None:
                handle = win32file.CreateFile(
                    dirpath, win32con.GENERIC_READ,
                    win32con.FILE_SHARE_READ | win32con.FILE_SHARE_WRITE
                    | win32con.FILE_SHARE_DELETE,
                    None, win32con.OPEN_EXISTING,
                    win32con.FILE_FLAG_BACKUP_SEMANTICS | win32con.FILE_FLAG_OVERLAPPED,
                    None)
            if ov is None:
                # pywin32 的 OVERLAPPED() 不会自己带事件 —— 必须手动建一个，
                # 否则 WaitForSingleObject 报"句柄无效"（踩过）。
                ov = pywintypes.OVERLAPPED()
                ov.hEvent = win32event.CreateEvent(None, 0, 0, None)
            # 一次只发起一个读，等它回来再发起下一个。
            # 不能在"超时"时重新发起 —— 上一次的 IO 还挂在系统里，重复发起会互相打架。
            win32file.ReadDirectoryChangesW(handle, buf, True, flags, ov, None)
            signalled = False
            while True:
                rc = win32event.WaitForSingleObject(ov.hEvent, 1000)
                if _GEN["v"] != gen or os.path.exists(STOP):
                    try:
                        win32file.CancelIoEx(handle, ov)
                    except Exception:
                        pass
                    break
                if rc == win32event.WAIT_OBJECT_0:
                    signalled = True
                    break
                if rc == win32event.WAIT_TIMEOUT:
                    continue                  # 一秒没动静：回头看看要不要退，接着等
                raise RuntimeError("等目录通知返回 %r" % (rc,))
            if not signalled:
                break
            n = win32file.GetOverlappedResult(handle, ov, False)
            win32event.ResetEvent(ov.hEvent)
            for act, name in _parse_dir_changes(buf, n):
                if not name or act not in (1, 3):      # 1=新增  3=改名进来
                    continue
                if not fnmatch.fnmatch(name.lower(), filt.lower()):
                    continue
                full = os.path.join(dirpath, name)
                _wait_stable(full, 3.0)
                req = _read_request(full) if name.lower().endswith(".json") else {}
                ev = {"name": name, "path": full, "dir": dirpath, "request": req,
                      "file": req.get("file") or "", "tool": req.get("tool") or ""}
                _fire(rule, name, "", "file-appear", ev=ev, once_per=name)
        except Exception:
            log("[%s] 文件门断线，2 秒后重连：%s"
                % (rule["id"], traceback.format_exc(limit=1).replace("\n", " ")))
            for h in (handle, getattr(ov, "hEvent", None) if ov else None):
                try:
                    if h is not None:
                        h.Close()
                except Exception:
                    pass
            handle = None
            ov = None
            time.sleep(2)
    for h in (handle, getattr(ov, "hEvent", None) if ov else None):
        try:
            if h is not None:
                h.Close()
        except Exception:
            pass


def _names_of(kind):
    return sorted({n for r in _RULES if r["type"] == kind for n in r["names"]})


def _make_sub(kind):
    """给一种事件类型建一个订阅，条件里把该类型所有 exe 名用 OR 拼起来。"""
    import win32com.client
    names = _names_of(kind)
    if not names:
        return None
    cls = ("__InstanceCreationEvent" if kind == "process-start"
           else "__InstanceDeletionEvent")
    where = " OR ".join("TargetInstance.Name='%s'" % n for n in names)
    q = ("SELECT * FROM %s WITHIN 1 WHERE TargetInstance ISA 'Win32_Process' AND (%s)"
         % (cls, where))
    loc = win32com.client.Dispatch("WbemScripting.SWbemLocator")
    svc = loc.ConnectServer(".", "root\\cimv2")
    return svc.ExecNotificationQuery(q)


def _sub_worker(kind, gen):
    """一种事件类型一个线程：建订阅 → 阻塞等 → 分派给匹配的规则。

    COM 每线程要自己初始化（pythoncom.CoInitialize），否则 NextEvent 会炸。
    """
    import pythoncom
    pythoncom.CoInitialize()
    sub = None
    fails = 0
    while not os.path.exists(STOP) and _GEN["v"] == gen:
        try:
            if sub is None:
                sub = _make_sub(kind)
                _SUBS[kind] = sub
                if sub is None:
                    break                       # 这类规则一条都没有，线程收工
                fails = 0
            ev = sub.NextEvent(WMI_TIMEOUT_MS)
            try:
                inst = ev.TargetInstance
                nm = str(inst.Name or "")
                try:
                    cl = str(inst.CommandLine or "")
                except Exception:
                    cl = ""
                pid = inst.ProcessId
            except Exception:
                continue
            for r in list(_RULES):
                if r["type"] != kind:
                    continue
                if _matches(r, nm, cl):
                    _fire(r, nm, pid, kind)
        except Exception as e:
            msg = str(e)
            if "超时" in msg or "timeout" in msg.lower():
                continue                        # 60 秒没事件 = 一切正常
            if "配额" in msg:
                # WMI 并发订阅的轮询内存用完了（默认约 8~9 个）。多半是历史泄漏的订阅还没被回收。
                # 不硬抢、不纠缠：降级轮询，功能一样，只是慢几秒。
                log("[%s] WMI 报配额违规（并发订阅额度约 8~9 个，多半是泄漏的订阅没回收），改为轮询" % kind)
                _switch_to_poll("WMI 配额违规：并发订阅额度已满（默认约 8~9 个；"
                                "想加大跑 fix-kit\\set-wmi-quota.cmd，或重启 WMI 服务清空）")
                break
            fails += 1
            log("[%s] 订阅断了（第 %d 次），%d 秒后重建：%s"
                % (kind, fails, min(30, 2 * fails), msg[:110]))
            try:
                if sub is not None:
                    sub.Cancel()
            except Exception:
                pass
            sub = None
            _SUBS[kind] = None
            time.sleep(min(30, 2 * fails))
    try:
        pythoncom.CoUninitialize()
    except Exception:
        pass


# ------------------------------------------------------------------ 规则表读写 / 界面接口
def read_raw():
    """读整张规则表（原始形状）、写盘时保留 _说明 / pollSec 这些顶层字段。"""
    try:
        with open(EVT, encoding="utf-8") as f:
            d = json.load(f)
        if not isinstance(d, dict):
            return {"rules": []}
        return d
    except Exception:
        return {"rules": []}


def split_cmd(line):
    """把一行命令切成参数数组。支持双引号包住带空格的路径。

    为什么不用 shlex：Windows 路径里的反斜杠会被它当转义符吃掉。
    这里只认一件事：**双引号里的空格不算分隔**，其余原样保留。
    """
    out, cur, q = [], [], False
    for ch in str(line or ""):
        if ch == '"':
            q = not q
            continue
        if ch in " \t" and not q:
            if cur:
                out.append("".join(cur))
                cur = []
            continue
        cur.append(ch)
    if cur:
        out.append("".join(cur))
    return out


def validate_rules(rules):
    """保存前把关。返回错误说明字符串；没问题返回 None。

    宁可拒绝保存，也不要把一张坏表写进去 —— 写坏了监听下次就起不来了。
    """
    if not isinstance(rules, list):
        return "rules 必须是数组"
    if len(rules) > 200:
        return "规则太多了（上限 200 条）"
    seen = set()
    for i, r in enumerate(rules):
        n = i + 1
        if not isinstance(r, dict):
            return "第 %d 条不是对象" % n
        rid = str(r.get("id") or "").strip()
        if not rid:
            return "第 %d 条缺 id" % n
        if rid in seen:
            return "id 重复：%s" % rid
        if len(rid) > 60:
            return "id 太长（%s）" % rid
        seen.add(rid)
        w = r.get("when") or {}
        if not isinstance(w, dict):
            return "第 %d 条 when 不是对象" % n
        wt = w.get("type")
        if wt in ("process-start", "process-stop"):
            if not str(w.get("name") or "").strip():
                return "第 %d 条缺 when.name（哪个程序）" % n
        elif wt == "file-appear":
            d = str(w.get("dir") or "").strip()
            if not d:
                return "第 %d 条文件门缺 when.dir（要盯哪个目录）" % n
            if ".." in d:
                return "第 %d 条 when.dir 里不许有 ..，请写完整路径" % n
            if not os.path.isdir(d.replace("{here}", KIT)):
                return "第 %d 条 when.dir 目录不存在：%s" % (n, d)
        else:
            return ("第 %d 条 when.type 只能是 process-start / process-stop / file-appear"
                    % n)
        acts = r.get("then")
        if not isinstance(acts, list) or not acts:
            return "第 %d 条没有 then 动作" % n
        for a in acts:
            if not isinstance(a, dict):
                return "第 %d 条的动作不是对象" % n
            t = a.get("type")
            if t not in ("run", "launch", "poke-guard", "log", "run-tool", "reply"):
                return ("第 %d 条动作类型不认识：%r"
                        "（支持 launch / run / run-tool / reply / poke-guard / log）" % (n, t))
            if t == "run-tool":
                tid = str(a.get("tool") or "").strip()
                if tid and not find_tool(tid):
                    return ("第 %d 条 run-tool 的工具 %r 没登记在 tools.json"
                            "（先登记才能用，这是红线）" % (n, tid))
            if t == "launch":
                exe = a.get("exe")
                if not isinstance(exe, str) or not exe.strip():
                    return "第 %d 条 launch 动作缺 exe（要启动哪个程序）" % n
            if t == "run":
                cmd = a.get("cmd")
                if isinstance(cmd, str):
                    if not cmd.strip():
                        return "第 %d 条 run 动作的 cmd 是空的" % n
                elif not (isinstance(cmd, list) and all(isinstance(x, str) for x in cmd)):
                    return "第 %d 条 run 动作的 cmd 必须是命令字符串或字符串数组" % n
        try:
            d = float(r.get("debounceSec") or 30)
            if d < 1 or d > 86400:
                return "第 %d 条 debounceSec 要在 1~86400 秒之间" % n
        except Exception:
            return "第 %d 条 debounceSec 不是数字" % n
    return None


def write_rules(rules):
    """整表写回：先写临时文件再替换，避免写到一半断电把表留成半截。

    顶层的 _说明 / pollSec 等字段原样保留 —— 界面只改 rules。
    """
    d = read_raw()
    d["rules"] = rules
    tmp = EVT + ".tmp"
    with open(tmp, "w", encoding="utf-8", newline="\n") as f:
        json.dump(d, f, ensure_ascii=False, indent=2)
        f.write("\n")
    os.replace(tmp, EVT)


def list_procs():
    """正在跑的进程名（去重、排序）。给"选程序"下拉用。

    只用 pid+name 枚举（约 10 毫秒），不取命令行 —— 快，且够用。
    """
    try:
        import psutil
        names = set()
        for p in psutil.process_iter(["name"]):
            n = str(p.info.get("name") or "").strip()
            if n:
                names.add(n)
        return sorted(names, key=str.lower)
    except Exception:
        return []


# ------------------------------------------------------------------ 程序目录
# 老板的话（2026-12-04）："下拉菜单相当于一个资源管理器，实际上这个事件触发器就是把两个
# 程序找出来绑定：前面一个程序运行时，另一个程序一起运行。"
#
# 所以这里不是一个"进程名列表"，而是一本**本机能启动的程序**. 三处来源合起来用：
#   1) 正在跑的进程 → 拿到 exe 的绝对路径（最准，肯定能启动）
#   2) 注册表 App Paths / 开始菜单快捷方式 → 人眼里的"程序"（Magpie、OBS 这些）
#   3) 常见安装目录浅扫 → 兜住没进开始菜单的绿色软件（本机很多装在 E:\ 下）
# 索引缓存 10 分钟；监听起来时后台先热一遍，头一次点"选程序"不用等。
_APPS = {"ts": 0.0, "list": [], "lock": threading.Lock(), "building": False}
_APPS_TTL = 600
_LAUNCH_EXT = (".exe", ".bat", ".cmd")
_APPS_MAX = 4000


def _walk_shallow(root, depth, ext=_LAUNCH_EXT):
    """浅扫目录，收集可启动文件。深度用完就停，不钻系统目录。"""
    try:
        with os.scandir(root) as it:
            ents = list(it)
    except OSError:
        return
    for e in ents:
        try:
            if e.is_dir(follow_symlinks=False):
                if depth > 1:
                    for x in _walk_shallow(e.path, depth - 1, ext):
                        yield x
            elif e.name.lower().endswith(ext):
                yield e
        except OSError:
            continue


def _app_paths_registry():
    """注册表 App Paths：一个 exe 名 → 一条完整路径。记事本、画图这类都在这。"""
    out = []
    try:
        import winreg
    except Exception:
        return out
    subs = [
        (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths"),
        (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\App Paths"),
        (winreg.HKEY_CURRENT_USER, r"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths"),
    ]
    for hive, sub in subs:
        try:
            k = winreg.OpenKey(hive, sub)
        except Exception:
            continue
        try:
            n = winreg.QueryInfoKey(k)[0]
            for i in range(min(n, 500)):
                try:
                    name = winreg.EnumKey(k, i)
                    kk = winreg.OpenKey(k, name)
                    try:
                        val = winreg.QueryValueEx(kk, "")[0]
                    finally:
                        winreg.CloseKey(kk)
                    if isinstance(val, str) and val.lower().endswith(".exe"):
                        out.append((name, val.strip('"'), ""))
                except Exception:
                    continue
        finally:
            winreg.CloseKey(k)
    return out


def _start_menu_shortcuts():
    """开始菜单的 .lnk → 目标 exe。这就是"人眼里那个程序"的名字。"""
    out = []
    roots = []
    for base in (os.environ.get("ProgramData"), os.environ.get("APPDATA")):
        if not base:
            continue
        p = os.path.join(base, "Microsoft", "Windows", "Start Menu", "Programs")
        if os.path.isdir(p):
            roots.append(p)
    if not roots:
        return out
    try:
        import pythoncom
        import win32com.client
        pythoncom.CoInitialize()
        sh = win32com.client.Dispatch("WScript.Shell")
    except Exception:
        return out
    lnks = []
    for r in roots:
        try:
            for dirpath, dirnames, filenames in os.walk(r):
                for fn in filenames:
                    if fn.lower().endswith(".lnk"):
                        lnks.append(os.path.join(dirpath, fn))
                if len(lnks) > 800:
                    break
        except OSError:
            continue
    for lnk in lnks[:_APPS_MAX]:
        try:
            sc = sh.CreateShortcut(lnk)
            t = str(sc.TargetPath or "").strip()
            if t.lower().endswith(".exe") and os.path.exists(t):
                out.append((os.path.splitext(os.path.basename(lnk))[0], t,
                            str(sc.Arguments or "").strip()))
        except Exception:
            continue
    return out


def _scan_roots():
    """要在哪里找程序：装软件的三个标准位置 + 非系统盘根目录（本机软件多在 E:\\）。"""
    roots, seen = [], set()

    def add(p, depth):
        if p and os.path.isdir(p):
            k = os.path.normcase(os.path.normpath(p))
            if k not in seen:
                seen.add(k)
                roots.append((p, depth))

    for k in ("ProgramFiles", "ProgramFiles(x86)"):
        add(os.environ.get(k), 3)
    la = os.environ.get("LOCALAPPDATA")
    if la:
        add(os.path.join(la, "Programs"), 3)
    try:
        import psutil
        for d in psutil.disk_partitions(all=False):
            mp = d.mountpoint
            # C:\ 根不扫：System32 里上千个系统 exe，全是噪音
            if mp and not mp.upper().startswith("C:"):
                add(mp, 2)
    except Exception:
        pass
    return roots


def build_apps():
    """重建程序索引。返回条数。失败也不抛 —— 大不了列表空着，手打路径照样能用。"""
    with _APPS["lock"]:
        if _APPS["building"]:
            return 0
        _APPS["building"] = True
    try:
        found = {}
        # 同一个 exe 可能被多处发现。哪一处的"名字"最像人话？开始菜单的快捷方式名
        # （"Magpie"）比进程名（"magpie-bun.exe"）好认，所以允许后面的来源**升格**前面的。
        prio = {"startmenu": 0, "running": 1, "registry": 2, "disk": 3}

        def add(name, path, args="", src=""):
            try:
                p = os.path.normpath(str(path).strip().strip('"'))
            except Exception:
                return
            if not p or not p.lower().endswith(_LAUNCH_EXT):
                return
            k = p.lower()
            old = found.get(k)
            if old:
                if prio.get(src, 9) < prio.get(old["from"], 9):
                    old["from"] = src
                    if name:
                        old["name"] = str(name)[:80]
                    if args:
                        old["args"] = str(args)[:200]
                return
            if not name:
                name = os.path.basename(p)
            low = os.path.basename(p).lower()
            if low.startswith("unins") or low.startswith("uninstall"):
                return
            found[k] = {"name": str(name)[:80], "path": p,
                        "args": str(args or "")[:200], "from": src}

        # 1) 正在跑的：路径一定是对的
        try:
            import psutil
            for p in psutil.process_iter(["name", "exe"]):
                try:
                    exe = p.info.get("exe")
                except Exception:
                    exe = None
                if exe:
                    add(p.info.get("name") or "", exe, "", "running")
        except Exception:
            pass
        # 2) 注册表 + 开始菜单：人眼里的"程序"
        for name, path, args in _app_paths_registry():
            add(name, path, args, "registry")
        for name, path, args in _start_menu_shortcuts():
            add(name, path, args, "startmenu")
        # 3) 浅扫安装目录：兜住绿色软件
        for root, depth in _scan_roots():
            for e in _walk_shallow(root, depth):
                add(os.path.splitext(e.name)[0], e.path, "", "disk")
                if len(found) >= _APPS_MAX:
                    break
            if len(found) >= _APPS_MAX:
                break

        # 排序按"人认得的程度"来：开始菜单里的 → 正在跑的 → 注册表登记的 → 盘里翻到的。
        # 纯按名字排，头一屏全是 360 全家桶和后台服务，找 Magpie 得往下翻。
        rank = {"startmenu": 0, "running": 1, "registry": 2, "disk": 3}
        lst = sorted(found.values(),
                     key=lambda x: (rank.get(x["from"], 9), x["name"].lower(), x["path"].lower()))
        with _APPS["lock"]:
            _APPS["list"] = lst
            _APPS["ts"] = time.time()
        log("程序目录已整理：%d 个可启动程序" % len(lst))
        return len(lst)
    finally:
        with _APPS["lock"]:
            _APPS["building"] = False


def apps_list(q="", refresh=False):
    """搜程序。q 会同时匹配名字和路径，所以"mag"能搜到 E:\\Magpie\\Magpie.exe。"""
    old = time.time() - (_APPS["ts"] or 0)
    if refresh or not _APPS["list"] or old > _APPS_TTL:
        build_apps()
    lst = list(_APPS["list"])
    q = (q or "").strip().lower()
    if q:
        lst = [a for a in lst
               if q in a["name"].lower() or q in a["path"].lower()]
    return lst, int(time.time() - (_APPS["ts"] or time.time()))


def fs_list(path=""):
    """列目录：给"浏览磁盘"用。只读，绝不动文件。"""
    path = (path or "").strip().strip('"')
    if not path:
        drives = []
        try:
            import psutil
            for d in psutil.disk_partitions(all=False):
                if d.mountpoint:
                    drives.append({"name": d.mountpoint, "path": d.mountpoint,
                                   "kind": "dir"})
        except Exception:
            for c in "CDEFGH":
                p = c + ":\\"
                if os.path.isdir(p):
                    drives.append({"name": p, "path": p, "kind": "dir"})
        return {"path": "", "parent": None, "items": drives[:26]}
    if not os.path.isabs(path):
        raise ValueError("要给绝对路径")
    if not os.path.isdir(path):
        raise ValueError("没有这个目录：%s" % path)
    dirs, files = [], []
    try:
        with os.scandir(path) as it:
            for e in it:
                try:
                    if e.is_dir(follow_symlinks=False):
                        dirs.append({"name": e.name, "path": e.path, "kind": "dir"})
                    elif e.name.lower().endswith(_LAUNCH_EXT):
                        files.append({"name": e.name, "path": e.path, "kind": "file"})
                except OSError:
                    continue
                if len(dirs) + len(files) > 800:
                    break
    except OSError as e:
        raise ValueError("读不了：%s" % e)
    dirs.sort(key=lambda x: x["name"].lower())
    files.sort(key=lambda x: x["name"].lower())
    norm = os.path.normpath(path)
    up = os.path.dirname(norm)
    # 盘根（E:\）的上一级是不存在的，dirname 会原样返回它自己 —— 别当成有效上级
    if not up or up.rstrip("\\/").lower() == norm.rstrip("\\/").lower():
        up = ""
    return {"path": path, "parent": up, "items": (dirs + files)[:600]}


# ------------------------------------------------------------------ 健康口
def _payload():
    hb = None
    try:
        with open(HB, encoding="ascii") as f:
            hb = f.read().strip()
    except Exception:
        pass
    with _LOCK:
        recent = list(_RECENT)[-5:]
    return {
        "ok": True,
        "name": "OMB-Evt-Watch",
        "pid": os.getpid(),
        "api_port": API_PORT,
        "started": _START["at"],
        "uptime_sec": (int(time.time() - _START["ts"]) if _START["ts"] else None),
        "mode": _MODE["using"],
        "rules": len(_RULES),
        "rule_ids": [r["id"] for r in _RULES],
        "recent": recent,
        "heartbeat": hb,
        "here": KIT,
        "inbox": INBOX,
        "outbox": OUTBOX,
    }


def start_api():
    """只听 127.0.0.1 的门：给人看页面、给 bot 改规则、报活。

    路由：
      GET  /                 可视化界面（evt_ui.html）
      GET  /health           报活（mode / 规则数 / 最近触发）
      GET  /api/rules        当前整张规则表（原始形状，含 _说明 等顶层字段）
      GET  /api/procs        正在跑的进程名（去重，旧接口）
      GET  /api/apps         可启动的程序索引（名字+完整路径），给"选程序"用
      GET  /api/fs           列某个目录（只读），给"浏览磁盘"用
      POST /api/save         整表保存 {rules:[...]} → 写盘 + 立刻重载
      POST /api/try          试跑 {id} → 执行它的动作
      GET  /reload           重读规则表（不写盘）

    **为什么 POST 要查 Origin**：这个端口只要在本机谁都能连，浏览器里的任意网页也能
    往 127.0.0.1 发 POST（CSRF）。所以只接受"自己页面发来的"或"没有 Origin 的"
    （curl / bot 调用不带 Origin）。别的网页想偷偷改规则，一律 403。
    """
    try:
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    except Exception:
        return None

    class H(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.0"

        def log_message(self, *a):
            pass

        def _send(self, obj, code=200):
            body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            try:
                self.send_response(code)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            except Exception:
                pass

        def _send_html(self, path):
            try:
                with open(path, encoding="utf-8") as f:
                    body = f.read().encode("utf-8")
            except Exception as e:
                self._send({"ok": False, "err": "界面文件读不到：%r" % (e,)}, 500)
                return
            try:
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(body)
            except Exception:
                pass

        def _origin_ok(self):
            o = (self.headers.get("Origin") or "").strip().lower()
            if not o or o == "null":
                return True                     # curl / bot / 本机脚本
            return o in ("http://127.0.0.1:%d" % API_PORT,
                         "http://localhost:%d" % API_PORT)

        def do_GET(self):
            raw = self.path or "/"
            path = raw.split("?")[0].rstrip("/") or "/"
            qs = {}
            if "?" in raw:
                try:
                    from urllib.parse import parse_qs
                    qs = {k: v[0] for k, v in parse_qs(raw.split("?", 1)[1]).items()}
                except Exception:
                    qs = {}
            if path in ("/health", "/status", "/ping"):
                self._send(_payload())
            elif path == "/":
                self._send_html(UI)
            elif path == "/api/rules":
                self._send({"ok": True, "rules": read_raw().get("rules") or [],
                            "file": EVT})
            elif path == "/api/procs":
                self._send({"ok": True, "names": list_procs()})
            elif path == "/api/tools":
                # 工具白名单（只读）：界面上"用哪个工具"就从这里选
                try:
                    ts = [{"id": t.get("id"), "name": t.get("name") or t.get("id"),
                           "exe": t.get("exe"), "acceptsFile": bool(t.get("acceptsFile")),
                           "why": t.get("why") or ""} for t in load_tools()]
                except Exception as e:
                    self._send({"ok": False, "err": "白名单读不了：%r" % (e,)}, 500)
                    return
                self._send({"ok": True, "rules": [], "tools": ts, "file": TOOLS})
            elif path == "/api/apps":
                # 可启动的程序清单（索引）：搜名字/路径，点一下就能绑
                try:
                    lst, age = apps_list(qs.get("q") or "",
                                         refresh=(qs.get("refresh") == "1"))
                except Exception as e:
                    self._send({"ok": False, "err": "整理程序目录失败：%r" % (e,)}, 500)
                    return
                self._send({"ok": True, "count": len(lst), "age_sec": age,
                            "apps": lst[:300]})
            elif path == "/api/fs":
                # 浏览磁盘（只读）：给"找不到就自己去翻"的场景
                try:
                    d = fs_list(qs.get("p") or "")
                except Exception as e:
                    self._send({"ok": False, "err": str(e)[:200]}, 400)
                    return
                self._send({"ok": True, **d})
            elif path == "/reload":
                n = reload_rules()
                self._send({"ok": True, "reloaded": n})
            else:
                self._send({"ok": False, "err": "unknown path"}, 404)

        def do_POST(self):
            path = (self.path or "/").split("?")[0].rstrip("/") or "/"
            if not self._origin_ok():
                self._send({"ok": False, "err": "只接受本机本页面发来的请求"}, 403)
                return
            try:
                n = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(n) if n > 0 else b"{}"
                body = json.loads(raw.decode("utf-8") or "{}")
            except Exception as e:
                self._send({"ok": False, "err": "请求体不是 JSON：%r" % (e,)}, 400)
                return

            if path == "/api/save":
                rules = body.get("rules")
                bad = validate_rules(rules)
                if bad:
                    self._send({"ok": False, "err": bad}, 400)
                    return
                try:
                    write_rules(rules)
                except Exception as e:
                    self._send({"ok": False, "err": "写盘失败：%r" % (e,)}, 500)
                    return
                n2 = reload_rules()
                log("规则表已从界面保存：%d 条（%s）"
                    % (len(rules), "、".join(str(r.get("id")) for r in rules) or "空"))
                self._send({"ok": True, "saved": len(rules), "loaded": n2})
            elif path == "/api/try":
                rid = str(body.get("id") or "")
                try:
                    rc = try_rule(rid)
                except Exception as e:
                    self._send({"ok": False, "err": str(e)[:200]}, 500)
                    return
                if rc == 0:
                    self._send({"ok": True, "tried": rid})
                else:
                    self._send({"ok": False, "err": "没找到这条规则：%s" % rid}, 404)
            else:
                self._send({"ok": False, "err": "unknown path"}, 404)

    try:
        srv = ThreadingHTTPServer(("127.0.0.1", API_PORT), H)
    except OSError as e:
        log("健康端口 %d 没开成（%s）" % (API_PORT, e))
        return None
    threading.Thread(target=srv.serve_forever, name="evt-api", daemon=True).start()
    # 先把程序索引热一遍（几秒），免得第一次点"选程序"干等
    threading.Thread(target=build_apps, name="apps-warm", daemon=True).start()
    return srv


def _beat():
    """只有常驻进程才写心跳。--try 这种短命调用绝对不许碰它 ——
    否则会把自己的 PID 写进去，下次 --status 就会误报"没在跑"。"""
    if not _START["ts"]:
        return
    try:
        with open(HB, "w", encoding="ascii") as f:
            f.write(str(os.getpid()))
        with open(STATE, "w", encoding="utf-8") as f:
            json.dump({"pid": os.getpid(), "at": time.strftime("%Y-%m-%d %H:%M:%S"),
                       "rules": len(_RULES)}, f, ensure_ascii=False)
    except Exception:
        pass


_RULES = []


def _sweep_on_start(rule):
    """装载规则时补扫一次：目标进程"现在"已经在跑，就当作刚发生。

    为什么需要（2026-12-03 实测发现）：evt-watch 由启动器在起 OMB 之后 5 秒左右拉起，
    那时 OMB 早就启动了，process-start 事件已经过去 —— 订阅建于事件之后，抓不到。
    补扫让"谁先起来"都不影响结果：铃晚挂上，也会先看一眼门开着没有。

    规则里要显式写 "fireOnStart": true 才扫（默认不扫，免得每次重启监听都触发一遍）。
    """
    if not rule.get("fireOnStart") or rule["type"] != "process-start":
        return
    try:
        import pythoncom
        import win32com.client
        pythoncom.CoInitialize()
        loc = win32com.client.Dispatch("WbemScripting.SWbemLocator")
        svc = loc.ConnectServer(".", "root\\cimv2")
        for nm in rule["names"]:
            q = ("SELECT Name, ProcessId, CommandLine FROM Win32_Process "
                 "WHERE Name='%s'" % nm)
            try:
                rows = svc.ExecQuery(q)
            except Exception:
                continue
            for p in rows:
                if _matches(rule, p.Name, getattr(p, "CommandLine", "") or ""):
                    log("[%s] 装载时补扫：%s 已在运行（PID=%s），补触发一次"
                        % (rule["id"], p.Name, p.ProcessId))
                    _fire(rule, p.Name, p.ProcessId, "start-sweep", force=True)
                    return
    except Exception:
        log("[%s] 装载补扫失败（不影响订阅）：%s"
            % (rule["id"], traceback.format_exc(limit=1).replace("\n", " ")))
    finally:
        try:
            import pythoncom
            pythoncom.CoUninitialize()
        except Exception:
            pass


def _file_sig(rules):
    """文件门的"监听对象签名"：改动作不用重启门，换目录/换过滤才需要。"""
    return tuple(sorted((r["id"], str(r["when"].get("dir") or ""),
                         str(r["when"].get("filter") or "*"))
                        for r in rules if r["type"] == "file-appear"))


def reload_rules():
    """重读规则表并（必要时）重建订阅。

    **2026-12-04 加的快路**：如果这次改的只是动作 / 备注 / 去抖，监听的那批 exe 名字
    一点没变，那就**一个订阅都不用动** —— 订阅是"这批名字的创建/删除通知"，动作变了
    只是在分派时读新的 `_RULES`。原来一律 Cancel+重建，而 Cancel 是异步的，额度紧张时
    重建会直接撞"配额违规"，把好好的事件模式打成轮询（实测：改个备注就降级了）。

    真要换名字时才重建：**先 Cancel 旧的再建新的** —— 不 Cancel 会累积订阅，撞配额。
    旧线程靠 gen 变化 + Cancel 自己退。
    """
    global _RULES
    kinds = ("process-start", "process-stop")
    old_names = {k: tuple(_names_of(k)) for k in kinds}
    old_files = _file_sig(_RULES)
    _RULES = load_rules()
    new_names = {k: tuple(_names_of(k)) for k in kinds}
    new_files = _file_sig(_RULES)

    if old_names == new_names and old_files == new_files and _MODE["using"] == "wmi":
        log("规则已更新：%d 条（%s），监听对象没变，订阅沿用（不重建，不碰配额）"
            % (len(_RULES), "、".join(r["id"] for r in _RULES) or "无"))
        _beat()
        return len(_RULES)

    _GEN["v"] += 1
    gen = _GEN["v"]
    for k, s in list(_SUBS.items()):
        try:
            if s is not None:
                s.Cancel()
        except Exception:
            pass
        _SUBS[k] = None
    if _MODE["using"] == "poll":
        # 已经在轮询模式：只换一代轮询线程（它读全局 _RULES，规则自动是新的）
        threading.Thread(target=_poll_worker, args=(gen,), daemon=True,
                         name="poll").start()
    else:
        for kind in kinds:
            if new_names[kind]:
                threading.Thread(target=_sub_worker, args=(kind, gen), daemon=True,
                                 name="sub-" + kind).start()
    for r in _RULES:
        if r["type"] == "file-appear":
            # 文件门不吃 WMI 额度，走系统目录通知，单独一条线程盯一个目录。
            threading.Thread(target=_file_worker, args=(r, gen), daemon=True,
                             name="file-" + r["id"]).start()
        else:
            threading.Thread(target=_sweep_on_start, args=(r,), daemon=True,
                             name="sweep-" + r["id"]).start()
    log("规则已装载：%d 条（%s），模式=%s"
        % (len(_RULES), "、".join(r["id"] for r in _RULES) or "无", _MODE["using"]))
    _beat()
    return len(_RULES)


# ------------------------------------------------------------------ 单实例 / 启停
_MUTEX_HANDLE = None


def acquire_lock():
    """单实例锁。拿到 True，别人已经拿着 False。

    2026-12-04 修：原来用 `ctypes.windll.kernel32` + `GetLastError()`，那个组合**读不准**
    （ctypes 默认不保存 last error），结果两个监听能同时跑：第二个照样去订 WMI、照样写日志，
    只是健康端口抢不到 —— 白白多占一份订阅额度，配额紧张时正是压死骆驼的那根草。
    现在用 `WinDLL(use_last_error=True)` + `get_last_error()`，并且把句柄存起来不让它被回收。
    """
    global _MUTEX_HANDLE
    if os.name != "nt":
        return True
    try:
        import ctypes
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        h = k32.CreateMutexW(None, False, MUTEX)
        if not h:
            return True                     # 连锁都建不了：别拦着启动
        if ctypes.get_last_error() == 183:  # ERROR_ALREADY_EXISTS
            return False
        _MUTEX_HANDLE = h                   # 存住，别让句柄被回收掉
        return True
    except Exception:
        return True


def pid_alive(pid):
    try:
        import ctypes
        h = ctypes.windll.kernel32.OpenProcess(0x1000, False, int(pid))  # type: ignore[attr-defined]
        if h:
            ctypes.windll.kernel32.CloseHandle(h)  # type: ignore[attr-defined]
            return True
    except Exception:
        pass
    return False


def read_pid():
    try:
        with open(HB, encoding="ascii") as f:
            return f.read().strip()
    except Exception:
        return None


def stop():
    p = read_pid()
    if p and pid_alive(p):
        try:
            with open(STOP, "w", encoding="ascii") as f:
                f.write("stop")
            log("收到 --stop，等它自己退")
        except Exception:
            pass
        return 0
    print("没有正在运行的监听")
    return 3


def status():
    print("事件触发器状态")
    p = read_pid()
    if p and pid_alive(p):
        try:
            age = time.time() - os.path.getmtime(HB)
        except Exception:
            age = -1
        print("  进程：PID %s，心跳 %.0f 秒前" % (p, age))
    else:
        print("  进程：没在跑")
    try:
        s = socket.create_connection(("127.0.0.1", API_PORT), 0.8)
        s.close()
        print("  健康端口：%d 在听" % API_PORT)
    except OSError:
        print("  健康端口：%d 没人听" % API_PORT)
    rs = load_rules()
    print("  规则：%d 条" % len(rs))
    for r in rs:
        print("    - %-16s %s  %s%s  去抖 %ds" % (
            r["id"], r["type"], "|".join(r["names"]),
            (" cmdline~" + r["cmdlineHas"]) if r["cmdlineHas"] else "", int(r["debounce"])))
    try:
        with open(LOG, encoding="utf-8") as f:
            tail = [x for x in f.read().splitlines() if x.strip()][-6:]
        if tail:
            print("  最近日志：")
            for x in tail:
                print("    " + x)
    except Exception:
        pass
    return 0


def try_rule(rule_id):
    """手动试跑一条规则：立刻执行它的 then 动作，不依赖真实事件。

    用途：改完规则想知道"动作配对了没有"，不用真去重启那个程序。
    """
    rs = load_rules()
    hit = [r for r in rs if r["id"] == rule_id]
    if not hit:
        print("没有这条规则：%s（现有：%s）" % (
            rule_id, "、".join(r["id"] for r in rs) or "无"))
        return 3

    class _Fake:
        Name = "(手动试跑)"
        ProcessId = "-"
        CommandLine = ""

    _fire(hit[0], "(手动试跑)", "-", "manual", force=True)
    print("已试跑 %s，去 logs\\events.log 看结果" % rule_id)
    return 0


def check():
    rs = load_rules()
    if not rs:
        print("规则表是空的或读不了：" + EVT)
        return 3
    print("规则表 OK：%d 条" % len(rs))
    for r in rs:
        print("  %-16s %-14s %s%s" % (r["id"], r["type"], "|".join(r["names"]),
                                      (" cmdline~" + r["cmdlineHas"]) if r["cmdlineHas"] else ""))
        for a in r["then"]:
            print("      → %s" % (a.get("type") if isinstance(a, dict) else a))
    return 0


def selftest():
    """自测：订阅 python.exe，然后自己起一个子进程，看能不能抓到。"""
    import pythoncom
    import win32com.client
    pythoncom.CoInitialize()
    print("订阅进程创建事件（python.exe）…")
    loc = win32com.client.Dispatch("WbemScripting.SWbemLocator")
    svc = loc.ConnectServer(".", "root\\cimv2")
    sub = svc.ExecNotificationQuery(
        "SELECT * FROM __InstanceCreationEvent WITHIN 1 "
        "WHERE TargetInstance ISA 'Win32_Process' AND TargetInstance.Name='python.exe'")
    time.sleep(0.4)
    t0 = time.time()
    p = subprocess.Popen([sys.executable, "-c", "import time;time.sleep(3)"])
    try:
        ev = sub.NextEvent(9000)
        inst = ev.TargetInstance
        print("✅ 抓到了：%s PID=%s，用时 %.1f 秒" % (inst.Name, inst.ProcessId, time.time() - t0))
        ok = True
    except Exception as e:
        print("❌ 没抓到：%s" % str(e)[:120])
        ok = False
    try:
        p.kill()
    except Exception:
        pass
    return 0 if ok else 2


def api_alive(port=None, timeout=0.8):
    """端口通不通。不通 = 常驻进程没在跑。"""
    try:
        s = socket.create_connection(("127.0.0.1", port or API_PORT), timeout)
        s.close()
        return True
    except OSError:
        return False


def reload_via_api(timeout=3.0):
    """让**正在跑的**监听从磁盘重读规则。它没在跑就返回 False（不报错）。

    为什么需要：--bind / 界面保存都是另一个进程写盘，常驻的那个不知道文件变了。
    重载走 HTTP，比"重启监听"轻得多，不会丢订阅、也不会漏事件。
    """
    try:
        s = socket.create_connection(("127.0.0.1", API_PORT), timeout)
        try:
            s.sendall(("GET /reload HTTP/1.0\r\nHost: 127.0.0.1\r\n\r\n").encode("ascii"))
            head = s.recv(200)
        finally:
            s.close()
        return head.find(b"200") >= 0
    except OSError:
        return False


def cmd_list(as_json=False):
    """列规则。给 bot 读：as_json 一行一条，便于解析。"""
    raw = read_raw()
    rs = raw.get("rules") or []
    if as_json:
        print(json.dumps({"ok": True, "file": EVT, "count": len(rs), "rules": rs},
                         ensure_ascii=False))
        return 0
    if not rs:
        print("规则表是空的：" + EVT)
        return 0
    print("共 %d 条（%s）" % (len(rs), EVT))
    for r in rs:
        w = r.get("when") or {}
        acts = r.get("then") or []
        print("  %-22s %-14s %-22s → %s  [去抖 %ss]%s"
              % (r.get("id"), w.get("type"), w.get("name"),
                 _acts_brief(acts), r.get("debounceSec") or 30,
                 "  补扫" if w.get("fireOnStart") else ""))
        if w.get("cmdlineHas"):
            print("  %-22s   只认命令行含 %r 的" % ("", w.get("cmdlineHas")))
        if r.get("why"):
            print("  %-22s   %s" % ("", r.get("why")))
    return 0


def _acts_brief(acts):
    out = []
    for a in acts or []:
        t = a.get("type")
        if t == "run":
            c = a.get("cmd")
            out.append("run " + (c if isinstance(c, str) else " ".join(c or [])))
        elif t == "poke-guard":
            out.append("叫醒守护")
        elif t == "launch":
            out.append("启动 " + os.path.basename(str(a.get("exe") or "?")))
        elif t == "log":
            out.append("记日志「%s」" % (a.get("text") or ""))
        elif t == "run-tool":
            out.append("执行工具「%s」" % (a.get("tool") or "按申请单"))
        elif t == "reply":
            out.append("回执「%s」" % (a.get("text") or ""))
        else:
            out.append(str(t))
    return "、".join(out) or "(无)"


def cmd_bind(a):
    """挂一盏铃（给 bot / 命令行用）。等价于在界面上填一遍表单。"""
    name = (a.bind or "").strip()
    if not name:
        print("要给程序名，例如 --bind OpenMausBot.exe")
        return 2
    typ = "process-stop" if a.stop_event else "process-start"
    when = {"type": typ, "name": name}
    if a.cmdline:
        when["cmdlineHas"] = a.cmdline
    if typ == "process-start" and not a.no_sweep:
        when["fireOnStart"] = True

    act = {"type": a.act or "poke-guard"}
    if act["type"] == "launch":
        if not a.exe:
            print("--act launch 要配 --exe \"程序完整路径\"")
            return 2
        act["exe"] = a.exe.strip().strip('"')
        if a.args:
            act["args"] = a.args
    elif act["type"] == "run":
        if not a.cmd:
            print("--act run 要配 --cmd \"命令\"")
            return 2
        act["cmd"] = split_cmd(a.cmd)
    elif act["type"] == "log":
        act["text"] = a.text or (name + (" 退出了" if a.stop_event else " 启动了"))
    elif act["type"] == "poke-guard":
        act["who"] = a.id or ""

    rid = (a.id or "").strip() or _auto_id(name, typ, [r.get("id") for r in (read_raw().get("rules") or [])])
    act["who"] = act.get("who") or rid

    rule = {"id": rid, "when": when, "then": [act],
            "debounceSec": max(1, int(a.debounce or 30))}
    if a.why:
        rule["why"] = a.why

    rs = read_raw().get("rules") or []
    i = next((k for k, r in enumerate(rs) if r.get("id") == rid), -1)
    if i >= 0:
        rs[i] = rule
        verb = "已更新"
    else:
        rs.append(rule)
        verb = "已新增"

    bad = validate_rules(rs)
    if bad:
        print("没写进去：" + bad)
        return 2
    write_rules(rs)
    live = reload_via_api()
    print("%s规则 %s：%s 一%s → %s%s"
          % (verb, rid, name, "退出" if a.stop_event else "启动",
             _acts_brief([act]), "（已通知在跑的监听重载）" if live else "（监听没在跑，下次起时生效）"))
    first = name.split("|")[0].strip().lower()
    if first in _SHELLS and not when.get("cmdlineHas"):
        print("⚠ %s 是所有黑窗口共用的壳，没写 --cmdline：每开一个命令行都会触发一次。"
              % first)
        print("  要盯某个批处理，请改用 --bind-bat 路径\\xxx.cmd（会自动填上文件名）。")
    return 0


# 批处理不是进程：双击 .bat 实际起的是 cmd.exe，批处理名只出现在它的命令行里。
# 所以"盯一个批处理"必须翻译成 cmd.exe + cmdlineHas=文件名。
_SHELLS = {"cmd.exe", "conhost.exe", "powershell.exe", "pwsh.exe",
           "wscript.exe", "cscript.exe"}


def cmd_bind_bat(a):
    """--bind-bat 路径\\xxx.cmd：自动换成「cmd.exe 且命令行含 xxx.cmd」。

    为什么要有这个命令：批处理在下拉菜单里永远找不到（它压根不是进程），
    手填 cmd.exe 又会把所有黑窗口都算进来。这里替你补齐那一半。
    """
    p = (a.bind_bat or "").strip().strip('"')
    base = os.path.basename(p)
    if not base:
        print("要给批处理路径，例如 --bind-bat E:\\start.cmd")
        return 2
    a.bind = "cmd.exe"
    if not a.cmdline:
        a.cmdline = base
    print("批处理不是进程，已翻译成：cmd.exe 且命令行含 %r" % a.cmdline)
    print("提醒：批处理常常一秒内跑完，可能来不及看见；它若只是把某个程序拉起来，"
          "直接 --bind 那个程序更稳。")
    return cmd_bind(a)


def cmd_bind_file(a):
    """--bind-file DIR：开一道文件门。

    这道门不走 WMI（用的是系统目录通知），所以**不吃订阅额度** ——
    想开多少道文件门都行，这是"多开几道门"最省的路。
    """
    d = os.path.abspath((a.bind_file or "").strip().strip('"').replace("{here}", KIT))
    if not d:
        print("要给目录，例如 --bind-file E:\\event-bell\\inbox")
        return 2
    if not os.path.isdir(d):
        try:
            os.makedirs(d, exist_ok=True)
            print("目录原本不存在，已新建：" + d)
        except Exception as e:
            print("目录不存在且建不了：%s（%s）" % (d, e))
            return 2

    filt = (a.filter or "*").strip() or "*"
    act = {"type": a.act or "run-tool"}
    if act["type"] == "run-tool":
        if a.tool:
            act["tool"] = a.tool.strip()
        # 不写 tool 也合法：由申请单里的 tool 字段决定（一扇总门分派多种工具）。
        # 工具最终仍要过 tools.json 白名单，AI 编一个没登记的名字只会被拒 + 记审计。
    elif act["type"] == "launch":
        if not a.exe:
            print("--act launch 要配 --exe \"程序完整路径\"")
            return 2
        act["exe"] = a.exe.strip().strip('"')
        if a.args:
            act["args"] = a.args
    elif act["type"] == "run":
        if not a.cmd:
            print("--act run 要配 --cmd \"命令\"")
            return 2
        act["cmd"] = split_cmd(a.cmd)
    elif act["type"] == "log":
        act["text"] = a.text or ("%s 里来了新文件" % os.path.basename(d))
    elif act["type"] == "reply":
        act["text"] = a.text or "收到"

    base = "".join(c if c.isalnum() else "-"
                   for c in os.path.basename(d).lower()).strip("-") or "door"
    rid = (a.id or "").strip() or ("file-" + base)
    rule = {"id": rid,
            "when": {"type": "file-appear", "dir": d, "filter": filt},
            "then": [act],
            "debounceSec": max(1, int(a.debounce or 3))}
    if a.why:
        rule["why"] = a.why

    rs = read_raw().get("rules") or []
    i = next((k for k, r in enumerate(rs) if r.get("id") == rid), -1)
    if i >= 0:
        rs[i] = rule
        verb = "已更新门"
    else:
        rs.append(rule)
        verb = "已新开一道门"
    bad = validate_rules(rs)
    if bad:
        print("没写进去：" + bad)
        return 2
    write_rules(rs)
    live = reload_via_api()
    print("%s %s：%s 里一出现 %s → %s%s"
          % (verb, rid, d, filt, _acts_brief([act]),
             "（已通知在跑的监听重载）" if live else "（监听没在跑，下次起时生效）"))
    return 0


def cmd_rm(rid):
    """删一盏铃。"""
    rs = read_raw().get("rules") or []
    left = [r for r in rs if r.get("id") != rid]
    if len(left) == len(rs):
        print("没有这条规则：%s（现有：%s）"
              % (rid, "、".join(str(r.get("id")) for r in rs) or "无"))
        return 3
    write_rules(left)
    live = reload_via_api()
    print("已删除 %s（剩 %d 条）%s" % (rid, len(left), "，已通知监听重载" if live else ""))
    return 0


def _auto_id(name, typ, existing):
    """从程序名生成一个能读的 id，重名就加序号。"""
    base = name.split("|")[0]
    if base.lower().endswith(".exe"):
        base = base[:-4]
    base = "".join(c if (c.isalnum() or c in "-_") else "-" for c in base).strip("-").lower()
    base = base or "rule"
    base += "-stopped" if typ == "process-stop" else "-started"
    if base not in existing:
        return base
    n = 2
    while "%s-%d" % (base, n) in existing:
        n += 1
    return "%s-%d" % (base, n)


# ------------------------------------------------------------------ 主流程
def daemon():
    if not acquire_lock():
        log("已有监听在跑，本次退出（PID %s）" % (read_pid() or "?"))
        return 3
    try:
        if os.path.exists(STOP):
            os.remove(STOP)
    except Exception:
        pass
    _START["at"] = time.strftime("%Y-%m-%d %H:%M:%S")
    _START["ts"] = time.time()
    log("=" * 56)
    log("事件监听启动 PID=%d，健康口 %d" % (os.getpid(), API_PORT))
    try:
        start_api()
    except Exception:
        log("健康端口异常：" + traceback.format_exc(limit=1).replace("\n", " "))
    reload_rules()
    while not os.path.exists(STOP):
        time.sleep(2)
    log("收到停止标志，监听退出")
    _GEN["v"] += 1
    return 0


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--daemon", action="store_true")
    ap.add_argument("--status", action="store_true")
    ap.add_argument("--stop", action="store_true")
    ap.add_argument("--restart", action="store_true")
    ap.add_argument("--check", action="store_true")
    ap.add_argument("--selftest", action="store_true")
    ap.add_argument("--watch", default=None, metavar="EXE")
    ap.add_argument("--try", dest="try_id", default=None, metavar="RULE_ID",
                    help="手动试跑一条规则（执行它的动作，不用等真事件）")
    # ---- 给界面 / bot 用的增删改（不用重启监听，改完自动通知它重载）----
    ap.add_argument("--list", dest="do_list", action="store_true",
                    help="列出所有规则（加 --json 输出 JSON）")
    ap.add_argument("--json", action="store_true", help="配合 --list：输出 JSON，便于程序解析")
    ap.add_argument("--bind", default=None, metavar="EXE",
                    help="挂一盏铃：这个程序一启动/退出就去做事")
    ap.add_argument("--stop-event", dest="stop_event", action="store_true",
                    help="配合 --bind：改成「退出时」而不是「启动时」")
    ap.add_argument("--cmdline", default=None, metavar="SUB",
                    help="配合 --bind：命令行必须含这个子串才算（多实例进程必填）")
    ap.add_argument("--bind-bat", dest="bind_bat", default=None, metavar="PATH",
                    help="挂一盏铃盯一个批处理（自动翻译成 cmd.exe + 文件名）")
    ap.add_argument("--bind-file", dest="bind_file", default=None, metavar="DIR",
                    help="开一道文件门：这个目录里一有新文件就响（不占 WMI 额度）")
    ap.add_argument("--filter", default="*", metavar="GLOB",
                    help="配合 --bind-file：只认这些文件名，如 *.json 或 *.csv|*.xlsx")
    ap.add_argument("--tool", default=None, metavar="TOOL_ID",
                    help="配合 --act run-tool：tools.json 里登记的工具 id")
    ap.add_argument("--act", default="poke-guard",
                    choices=["poke-guard", "launch", "run", "log", "run-tool", "reply"],
                    help="配合 --bind：然后做什么（默认叫醒守护）")
    ap.add_argument("--exe", default=None,
                    help="配合 --act launch：要启动的程序完整路径")
    ap.add_argument("--args", default=None, help="配合 --act launch：启动参数（可选）")
    ap.add_argument("--cmd", default=None, help="配合 --act run：要跑的命令")
    ap.add_argument("--text", default=None, help="配合 --act log：日志里写什么")
    ap.add_argument("--debounce", default=30, help="配合 --bind：多少秒内不重复（默认 30）")
    ap.add_argument("--no-sweep", action="store_true",
                    help="配合 --bind：监听起来时若已在跑，不补触发")
    ap.add_argument("--why", default=None, help="配合 --bind：备注")
    ap.add_argument("--id", default=None, help="配合 --bind：指定规则 id（不填自动生成）")
    ap.add_argument("--rm", dest="rm_id", default=None, metavar="RULE_ID",
                    help="删一盏铃")
    ap.add_argument("--open", dest="do_open", action="store_true",
                    help="在浏览器里打开可视化界面")
    a = ap.parse_args()

    if a.do_open:
        import webbrowser
        url = "http://127.0.0.1:%d/" % API_PORT
        if not api_alive():
            print("监听好像没在跑（%s 不通）。先 --daemon 起一个，或重启你的启动器。" % url)
            return 3
        webbrowser.open(url)
        print("已在浏览器打开：" + url)
        return 0
    if a.do_list:
        return cmd_list(a.json)
    if a.bind:
        return cmd_bind(a)
    if a.bind_bat:
        return cmd_bind_bat(a)
    if a.bind_file:
        return cmd_bind_file(a)
    if a.rm_id:
        return cmd_rm(a.rm_id)
    if a.try_id:
        return try_rule(a.try_id)
    if a.check:
        return check()
    if a.selftest:
        return selftest()
    if a.stop:
        return stop()
    if a.status:
        return status()
    if a.restart:
        stop()
        time.sleep(2.5)
        pyw = _pyw()
        subprocess.Popen([pyw, os.path.abspath(__file__), "--daemon"],
                         cwd=KIT, creationflags=DETACHED, close_fds=True,
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL)
        print("已重启（新 PID 起来后看 --status）")
        return 0
    if a.watch:
        # 临时盯一个 exe，打到控制台，方便调试规则
        import pythoncom
        import win32com.client
        pythoncom.CoInitialize()
        loc = win32com.client.Dispatch("WbemScripting.SWbemLocator")
        svc = loc.ConnectServer(".", "root\\cimv2")
        sub = svc.ExecNotificationQuery(
            "SELECT * FROM __InstanceCreationEvent WITHIN 1 "
            "WHERE TargetInstance ISA 'Win32_Process' AND TargetInstance.Name='%s'" % a.watch)
        print("盯着 %s，Ctrl+C 结束" % a.watch)
        try:
            while True:
                ev = sub.NextEvent(600000)
                print("%s  %s PID=%s" % (time.strftime("%H:%M:%S"), ev.TargetInstance.Name,
                                         ev.TargetInstance.ProcessId))
        except KeyboardInterrupt:
            return 0
    if a.daemon:
        return daemon()
    ap.print_help()
    return 0


if __name__ == "__main__":
    sys.exit(main())
