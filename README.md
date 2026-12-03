# Event Bell · 事件触发器

> 象在门上挂了一个铃——门一开，铃就响。
>
> 某个程序一启动 / 一退出 / 某个文件夹里出现新文件，就去做约定的事。不用轮询，不用开机自启，不改别人的程序。

一个 Windows 上的小工具（Python，单文件，无外部服务）：**监听进程的诞生与消亡、以及文件夹里新落下的文件，按你写的规则触发动作**。

```
你写一条规则：  OpenMausBot.exe 一启动  →  跑这条命令
它就真的在 0.8 秒内去做，之后一直安静地挂着，CPU ≈ 0
```

**门有两种，想开多少道开多少道：**

| 门 | 盯什么 | 花不花 WMI 额度 |
|---|---|---|
| **进程门** `process-start` / `process-stop` | 某个 exe 启动 / 退出 | 一份订阅能盯约 **400 个程序名**，两类事件共 **2 份订阅** |
| **文件门** `file-appear` | 某个文件夹里出现新文件（可只认 `*.json`） | **不花**。走系统目录通知，一个目录一个句柄 |

这就是"多开几道门"的正路：**文件门随便开，进程门靠名单**。

**最短的用法，就是把两个程序绑在一起**——它本质上是"程序 A 一跑，程序 B 也跟着跑"：

```
界面里两步：
① 哪个程序      [Magpie.exe        ] [选程序…]     ← 从清单里挑，不用背名字
② 然后做什么    [启动另一个程序    ]
   启动哪个程序 [E:\…\Magpie.exe   ] [选程序…]     ← 也可以从清单里挑
```

命令行一行等价：

```bash
python evt_watch.py --bind OpenMausBot.exe --act launch --exe "E:\Magpie\Magpie.exe"
```

不用写命令行、不用记参数、不用管工作目录——**只要挑出那个可执行文件**。
（"选程序"背后是一本本机程序索引：正在跑的 + 开始菜单里的 + 注册表登记的 + 常见安装目录浅扫，
见下面的 `/api/apps`；找不到就"浏览磁盘…"自己翻。）

---

## 为什么不用轮询

| | 轮询（每 N 秒查一遍进程表） | 本工具（订阅系统事件） |
|---|---|---|
| 它不知道的事 | **什么时候**会发生 | **会不会**发生 |
| 做法 | 隔一会儿去推一下门 | 门一动就有人叫我 |
| 延迟 | 平均 N/2 秒，最坏 N 秒 | **实测 0.7~0.8 秒** |
| 等待时开销 | 每轮扫一遍全表 | **≈ 0**（挂在系统调用上，不是在转圈） |
| 频繁扫描 | 容易被安全软件当成可疑行为 | 系统自己做，轮不到我 |

延迟不稳、还一直在耗电的事，交给系统做更合适。

## 为什么不去改目标程序的代码

想"某个程序一启动就做事"，最直觉的做法是往它自己的代码里塞一段钩子。代价是：

1. 只要它一升级，钩子就没了，而且**没有任何提示**；
2. 往别人的程序主体里塞自启逻辑，正是杀软最敏感的行为；
3. 出问题时你分不清是程序坏了还是你的钩子坏了。

所以铃挂在**门外**（操作系统的进程通知），不挂在**门里**。

---

## 快速开始

需要 Windows + Python 3.9+（本机实测 3.13 / 3.15 都可）。

```bash
git clone <this-repo>
cd event-bell

pip install -r requirements.txt

# 1) 常驻起来
python evt_watch.py --daemon

# 2) 打开界面（浏览器）
python evt_watch.py --open
```

界面上就是一张表：**哪个程序 `→` 什么时候 `→` 做什么**。填完点保存，立刻生效，不用重启任何东西。

不想用界面的，命令行一样能挂：

```bash
# 记事本一启动，就在日志里记一笔
python evt_watch.py --bind notepad.exe --act log --text "记事本开了"

# 某个程序启动后，跑一条命令（{here} = 本脚本目录，{pyw} = pythonw 全路径）
python evt_watch.py --bind MyApp.exe --act run --cmd "{pyw} {here}\on_start.py"

# 某个程序退出时，跑清理命令
python evt_watch.py --bind MyApp.exe --stop-event --act run --cmd "cleanup.bat"

# 看现在挂了哪些铃
python evt_watch.py --list
```

---

## 三种用法

### 一、可视化界面

`python evt_watch.py --open`，或直接访问 <http://127.0.0.1:47323/>。

界面会显示：当前是事件模式还是轮询模式、挂了几条规则、最近响过哪几次。左边是已有规则（可改 / 试跑 / 删），右边是新建表单，"哪个程序"一栏可以从**正在运行的进程**里挑。

界面就是一个 `evt_ui.html` 单文件，没有 CDN、没有框架、不联网。

### 二、命令行（也可以给 AI agent 调用）

| 命令 | 做什么 |
|---|---|
| `--list [--json]` | 列出规则。`--json` 输出机器可读格式 |
| `--bind EXE` | 加一条规则 |
| `--bind-bat PATH` | 盯一个批处理（自动换成 `cmd.exe` + 文件名） |
| `--rm RULE_ID` | 删一条规则 |
| `--try RULE_ID` | 试跑：立刻执行它的动作，不用真去重启那个程序 |
| `--check` | 只检查规则表写对了没有 |
| `--selftest` | 自测：起一个子进程，看能不能真抓到 |
| `--status` | 状态：模式、规则数、最近触发 |
| `--daemon` / `--stop` / `--restart` | 常驻进程的起停 |
| `--watch EXE` | 临时盯某个 exe，打到控制台（调试用） |

`--bind` 的全部参数：

```
--bind EXE            程序名（多个用 | 分隔）
  --stop-event        改成"退出时"而不是"启动时"
  --cmdline SUB       命令行必须含这个子串才算（多实例进程必填）
  --act TYPE          poke-guard / launch / run / run-tool / reply / log
  --exe PATH          --act launch 时要启动的程序（完整路径）
  --args "…"          --act launch 时的启动参数（可选）
  --cmd CMD           --act run 时要跑的命令
  --tool ID           --act run-tool 时要执行的工具（tools.json 里登记的 id）
  --text TXT          --act log / reply 时写什么
  --debounce SEC      多少秒内不重复，默认 30
  --no-sweep          监听起来时若已在跑，不补触发
  --why NOTE          备注
  --id ID             指定规则 id（不填自动生成）
```

`--bind-file` 开一道文件门（盯目录，不吃 WMI 额度）：

```
--bind-file DIR       要盯的文件夹（不存在会自动建）
  --filter GLOB       只认这些文件名，如 *.json 或 *.csv|*.xlsx（默认 *）
  --act TYPE          同上；文件门默认 run-tool
  --debounce SEC      多少秒内不重复，默认 3（按「规则+文件名」各算各的）
```

```bash
# 开一道门：inbox 里出现 .json，就按申请单执行工具
python evt_watch.py --bind-file .\inbox --filter *.json --act run-tool

# 开一道门：watch 目录里出现 .csv，就用记事本打开
python evt_watch.py --bind-file E:\watch --filter *.csv --act launch --exe C:\Windows\notepad.exe
```

"两个程序绑一起"最常用的写法：

```bash
# OMB 一起来，就把 Magpie 打开（只管哪个 exe，不用写命令行）
python evt_watch.py --bind OpenMausBot.exe --act launch --exe "C:\Users\guxj\AppData\Local\Programs\magpie\magpie.exe"
```

改完立即生效：`--bind` / `--rm` 会自动通知**正在跑的那个常驻进程**重载，不用重启。

### 三、HTTP 接口

只监听 `127.0.0.1`，不对外。

```
GET  /              可视化界面
GET  /health        报活（mode / 规则数 / 最近触发 / 运行时长）
GET  /api/rules     整张规则表（原始 JSON）
GET  /api/procs     正在跑的进程名（去重）
GET  /api/tools     工具白名单（tools.json，只读），给"用哪个工具"下拉用
GET  /api/apps?q=   可启动的程序清单（名字 + 完整路径），给"选程序"用
GET  /api/fs?p=     列某个目录（只读），给"浏览磁盘"用
POST /api/save      整表保存 {"rules":[...]} → 写盘并立刻生效
POST /api/try       试跑 {"id":"规则id"}
GET  /reload        重读磁盘上的规则表
```

`/api/apps` 是个**索引**，三处来源合起来：正在跑的进程、开始菜单快捷方式、注册表 `App Paths`，
再加常见安装目录浅扫（`Program Files*`、`%LOCALAPPDATA%\Programs`、非系统盘根目录两层）。
同一个 exe 被多处发现时，用**最像人话的那个名字**（开始菜单里的 `Magpie` 优先于进程名
`magpie-bun.exe`）。索引缓存 10 分钟，监听起来时后台先热一遍。

一个 curl 就能给 agent 用：

```bash
curl -s 127.0.0.1:47323/api/rules
curl -s -X POST 127.0.0.1:47323/api/save \
     -H "Content-Type: application/json" \
     -d '{"rules":[{"id":"x","when":{"type":"process-start","name":"foo.exe"},
                    "then":[{"type":"log","text":"foo 起来了"}],"debounceSec":30}]}'
```

> **POST 只接受"本机本页面"或"没有 Origin 的请求"**（curl / 脚本不带 Origin）。
> 浏览器里任何别的网页想偷偷往 127.0.0.1 发 POST 改你的规则，会拿到 403。
> 这个端口没有密码，因为只有本机能连；如果你要跨机器用，请自己套一层鉴权。

---

## 规则怎么写

```json
{
  "id": "omb-started",
  "when": {
    "type": "process-start",
    "name": "OpenMausBot.exe",
    "cmdlineHas": "freellmapi",
    "fireOnStart": true
  },
  "then": [
    { "type": "poke-guard", "who": "omb-started" }
  ],
  "debounceSec": 60,
  "why": "给自己看的备注，可不填"
}
```

| 字段 | 意思 | 注意 |
|---|---|---|
| `when.type` | `process-start` / `process-stop` / `file-appear` | 启动 / 退出 / 文件夹里出现新文件 |
| `when.name` | exe 名，不分大小写（进程门用） | **多个用 `\|` 分隔**：`"node.exe\|python.exe"` |
| `when.dir` | 要盯的文件夹（文件门用） | 可用 `{here}` 占位符 |
| `when.filter` | 只认哪些文件名（文件门用） | `*.json`；多个用 `\|`：`"*.csv\|*.xlsx"`；默认 `*` |
| `when.cmdlineHas` | 命令行必须含这个子串 | **多实例进程必填**。`node.exe` 往往有好几份（网关、代理、各种服务），只看名字会全都误触发 |
| `when.fireOnStart` | 监听起来时若目标已在跑，补触发一次 | 监听通常比目标晚起几秒，不勾就抓不到"开机那一次" |
| `then[].type` | `launch` / `run` / `run-tool` / `reply` / `poke-guard` / `log` | 见下表 |
| `then[].cmd` | 命令数组 | 支持 `{pyw}`、`{here}` 占位符 |
| `debounceSec` | 同一条规则多少秒内不重复 | 默认 30；文件门按「规则+文件名」各算各的 |

### 六种动作

- **`launch`**：启动一个程序。只给 exe 路径（`+ 可选 args`），工作目录自动取 exe 所在目录。
- **`run`**：起一条完整命令（脱离父进程，不会因为监听退出而被带走）。高级用法。
- **`run-tool`**：按 `tools.json` 白名单执行一个工具。`tool` 可以不写 —— 那就由申请单里的 `tool` 字段决定（**一扇总门分派多种工具**）。
- **`reply`**：只写一张回执（确认收到，不干活）。
- **`poke-guard`**：打个 HTTP 请求叫醒另一个本机程序（默认端口 `47322`）。
  这是给"已经有一个常驻巡检进程"的场景准备的。**没装那个守护也没关系**——它只会在日志里写"没回应"，不会报错。
- **`log`**：只往 `logs/events.log` 写一行。最安全，用来先确认"规则真的被触发了"。

---

## 第二类：让 AI "开个门"，你替它动手

有些事 AI 自己办不到 —— 它没有权限、没有界面、或者那个程序只能在桌面点。
但**它能写文件**。所以给它一扇"只能写信、不能动手"的门：

```
AI 把申请单丢进 inbox        ← 门（AI 碰得到）
        ↓
本程序查 tools.json 白名单   ← 铃（AI 碰不到它的执行身份）
        ↓
办完把回执写进 outbox        ← AI 读回执拿结果
```

申请单就一行 JSON，丢进被盯的文件夹就行：

```json
{"tool": "hash", "file": "D:\\某个文件.bin"}
```

回执自动落在 `outbox\同名.result.json`：

```json
{"ok": true, "tool": "hash", "code": 0,
 "out": "SHA1 的 ... 哈希:\r\n7e607092...\r\nCertUtil: -hashfile 命令成功完成。"}
```

### 三步配起来

**1) 登记工具**（`tools.json` —— 只有人能改，AI 改不进去）

```json
{"tools": [
  {"id": "hash",
   "exe": "C:\\Windows\\System32\\certutil.exe",
   "args": ["-hashfile"],
   "acceptsFile": true,
   "timeoutSec": 60}
]}
```

**2) 开一道文件门**（界面里 ② 选"某个文件夹里出现新文件时"，或一行命令）

```bash
python evt_watch.py --bind-file .\inbox --filter *.json --act run-tool
```

**3) 让 AI 写申请单**。它只需要文件读写权限。

### 三条红线（这份设计不能松）

| 红线 | 为什么 |
|---|---|
| **AI 只能说"用哪个工具、处理哪个文件"** | 说"执行什么命令"就等于把整台机器交出去。参数写死在 `tools.json` 里 |
| **没登记的一律拒绝，拒绝也记日志** | 拒绝是审计，不是报错。日志里能看到"某个 AI 试图调 format-disk，被拒" |
| **列表传参，不经 shell；路径再查一次** | 纵深防御：将来谁把代码改成 `shell=True`，也不至于被拼进命令 |

需要不同用法？**登记多个 id，每个 id 一套固定参数**。不要给 AI 一个"万能参数"。

### 它不适合什么

- 需要 UAC 提权的程序：本程序以普通用户身份跑，起不了。真要办，给它建一个"以最高权限运行"的计划任务，再把 `schtasks /run /tn 名字` 登记成一个工具 —— **这一步必须人工做一次**，AI 不能自己加。
- 长时间跑的服务：这是"办一件事、拿回执"，不是进程管理器。要常驻的交给启动器（`services.json`）。

---

## 想盯一个批处理（.bat / .cmd）？它不是进程

这是最容易卡住的一件事，先说结论：

**批处理永远不在下拉菜单里，因为下拉里是"进程名"，而批处理不是进程。**
双击 `启动网关.cmd`，系统真正起的是 `cmd.exe`，批处理的名字只出现在它的**命令行**里，而且这个 `cmd.exe` 常常一秒内就退出。

所以"盯批处理"要拆成两件事：认 `cmd.exe` 这个壳 + 认命令行里那个文件名。

```bash
# 一条命令搞定（自动翻译成 cmd.exe + 文件名）
python evt_watch.py --bind-bat "E:\tools\启动网关.cmd" --act poke-guard

# 等价于手工写：
python evt_watch.py --bind cmd.exe --cmdline 启动网关.cmd --act poke-guard
```

界面上也一样：点「选程序…」，翻到 `.bat` 选中 —— 它会自动填成 `cmd.exe` + 文件名。
**① 是可以手打的输入框，清单只是候选**，不是白名单。

### 但更好的做法是：别盯批处理，盯它启动的那个程序

```
启动网关.cmd  →  里面其实就一行： ocx.exe start
```

那就直接 `--bind ocx.exe`。理由三条：

1. **不管谁启动的都能抓到。** 双击、别的脚本调、任务计划调——`ocx.exe` 一样会起来；盯 `cmd.exe` 只能抓到"有人开了个黑窗口"。
2. **不会误触发。** `cmd.exe` 是所有批处理、所有 `cmd /c`、装个驱动跑个脚本都共用的壳。不填命令行关键字，每开一个黑窗口都响一次；填了关键字，又容易因为路径里多个空格、引号、短名（`PROGRA~1`）而错配。
3. **语义对得上。** 你真正关心的是"服务起来了"，不是"有人跑了个脚本"。

一句话：**批处理是手，程序才是目的。手挥完了不代表事成了。**

### 那批处理里没有新进程怎么办

比如它只是改注册表、挪文件、删缓存——没有长命进程可盯。这时进程事件天生不适合，
不要硬凑（`cmd.exe` 抓得到，但你分不清是哪一个、也不知道做完没有）。这种情况要的是"盯结果"：
文件出现了、端口通了、日志里多了一行。本工具只做进程事件，这类需求得另加 `when.type`（见"扩展点"）。

---


Windows 上要知道"有新进程了"，用户态只有两条路：**WMI 事件** 和 **ETW**。ETW 要开内核会话、解析二进制日志，太重。本工具用 WMI：

```python
sub = svc.ExecNotificationQuery(
    "SELECT * FROM __InstanceOperationEvent WITHIN 1 "
    "WHERE TargetInstance ISA 'Win32_Process'")
ev = sub.NextEvent(60000)      # 阻塞等；没事件就一直挂着，CPU 为 0
```

`WITHIN 1` 的 1 秒粒度轮询**由系统做**，我们的进程只是在等，不消耗 CPU。

### 双模：收不到通知就自己看

有些机器上 WMI 可能抢不到订阅（配额被别人占着、服务异常）。这时**自动降级成轮询**，功能一点不少：

| 模式 | 做法 | `/health` 里的 `mode` |
|---|---|---|
| `wmi` | 订阅系统事件，阻塞等待 | `"wmi"` |
| `poll` | 每 `pollSec` 秒（默认 5）枚举一次进程表比对差集 | `"poll"` |

降级会在日志里写一行原因，然后照常干活。**不会因为一条路不通就整个停摆。**

实测：`wmi` 模式 0.7~0.8 秒、CPU≈0；`poll` 模式 5 秒内、CPU≈0.2%。

---

## 边界与坑（诚实版）

**1. 只支持 Windows。** 核心依赖 WMI 事件。要跨平台得另写 inotify / kqueue / FSEvents 那套，本仓库没做。

**2. WMI 的并发订阅有配额，默认只够挂 8~9 个。** 但**这几乎不影响你**——要分清两件事：

| | 占配额吗 |
|---|---|
| 加一条规则（多挂一盏铃） | **不占**。订阅是"所有进程的启动/退出"的全局粗筛，回来后再用规则精细匹配，挂 100 条也只占 1 份 |
| 加一类新事件（文件变化、USB 插入…） | 占 1 份 |

本工具自己只用 2 份（启动 1 + 退出 1）。

想把这个额度改大，别去改注册表 `Max Async Result Queue Size`（那是异步结果队列，改了没用，实测过）。真正的旋钮是：

```powershell
Get-CimInstance -Namespace root -ClassName __ArbitratorConfiguration
#   PollingMemoryPerUser = 5000000  ← 5 MB，卡的就是它
```

`WITHIN n` 的查询在 WMI 内部按"轮询指令"跑，每条订阅约吃 0.7 MB，所以 5 MB 只够 7 个左右。把它提到 50 MB（`52428800`）、`PollingMemoryTotal` 提到 500 MB，实测能挂 **79 个**，而且**热生效**，不用重启 WMI 服务。

仓库里带了一个 `set-wmi-quota.cmd`：双击、过一下 UAC，它会备份原值到 `wmi-quota-backup.json`、改值、然后自己跑一遍前后对比。想手动复核可以单独跑 `python wmi_quota_probe.py`（会逐条打点，不会像死掉一样）。

**3. 报"配额违规"先怀疑自己。** 如果你反复重启监听，而旧订阅没被取消，会在 WMI 服务里堆积，把额度挤满——症状是"明明没人用，却一个订阅都建不起来"。本工具已经处理了这点（按事件类型各一份 + 重载前先 `Cancel`）。道理对所有"订阅型"服务都成立：**先检查自己有没有泄漏，再怪系统。**

**3.1 降级是临时的，会自己爬回来。** 一旦降级成 `poll`，后台每 5 分钟（头一次 60 秒）试建一个空订阅探路；额度回来了就自动切回 `wmi`，日志写一行"WMI 订阅额度回来了"。**能自己爬回来的降级才叫降级，爬不回来的是残废。**

**4. `node.exe` 这类多实例进程，不写 `cmdlineHas` 一定误触发。** 只看名字分不出是哪一个。

**5. 60 秒没事件是正常的。** `NextEvent(60000)` 超时就继续等，代码里专门把它当"一切正常"。别看到"已超时"以为挂了。

**6. 常驻进程不要从"某个命令会话"里起。** 很多执行环境会在命令结束时回收整棵进程树，看起来像"刚起来就没了"。真实部署时交给系统自启 / 任务计划 / 你已有的启动器。

**7. 短命进程抓得到，但只在 `wmi` 模式下抓得到。** 实测：一个只剩 `@echo off`、跑完即退（几十毫秒）的 `.cmd`，连跑 9 次，**9 次全中**（`wmi` 模式）。
但这是系统替我们缓了一下，别把它当保证——一旦降级成 `poll`（5 秒扫一次表），这种进程**必然被漏**。
所以：靠 `cmd.exe` 承载的短命动作，只适合"事后记一笔"，不适合当"必须每次都触发"的开关。

---

## 扩展点（想加东西的话）

- **加动作类型**：`_run_action()` 里加一个 `elif typ == "..."`，然后在 `validate_rules()` 的白名单里放行。
- **加事件类型**（文件变化、USB 插入、网络断开）：在 `reload_rules()` 里多建一份订阅，`_sub_worker` 按 kind 分派。注意上面第 2 条配额。
- **加触发条件**（"只在某个时间窗口内"、"只在某个目录下启动"）：在 `_matches()` 里加判断，它已经统一收 `(name, cmdline)` 两个字符串，不依赖来源。
- **换前端**：`evt_ui.html` 是纯静态单文件，`/api/*` 保持形状就能整套换掉。

## 目录结构

```
evt_watch.py        主程序（单文件，标准库 + pywin32/psutil）
evt_ui.html         可视化界面（单文件，无依赖）
events.json         规则表（改它 / 或者用界面改）
tools.json          工具白名单（"AI 开个门，你替它办"的那份名单）
inbox/              AI 往这儿丢申请单（.json）
outbox/             回执落在这儿（同名 .result.json）
requirements.txt
logs/events.log     运行日志（自动创建，已 gitignore）
```

状态文件（心跳 / 停止标志）默认放在脚本目录；如果 `~/.openmausbot` 存在则放那里（历史兼容）。
可用 `EVT_STATE_DIR`、`EVT_LOG`、`OMB_EVENTS`、`OMB_TOOLS`、`OMB_INBOX`、`OMB_OUTBOX`、`OMB_EVT_API` 覆盖。

## License

MIT
