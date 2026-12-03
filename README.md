# Event Bell · 事件触发器

> 象在门上挂了一个铃——门一开，铃就响。
>
> 某个程序一启动 / 一退出，就去做约定的事。不用轮询，不用开机自启，不改别人的程序。

一个 Windows 上的小工具（Python，单文件，无外部服务）：**监听进程的诞生与消亡，按你写的规则触发动作**。

```
你写一条规则：  OpenMausBot.exe 一启动  →  跑这条命令
它就真的在 0.8 秒内去做，之后一直安静地挂着，CPU ≈ 0
```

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
  --act TYPE          poke-guard（默认）/ run / log
  --cmd CMD           --act run 时要跑的命令
  --text TXT          --act log 时日志里写什么
  --debounce SEC      多少秒内不重复，默认 30
  --no-sweep          监听起来时若已在跑，不补触发
  --why NOTE          备注
  --id ID             指定规则 id（不填自动生成）
```

改完立即生效：`--bind` / `--rm` 会自动通知**正在跑的那个常驻进程**重载，不用重启。

### 三、HTTP 接口

只监听 `127.0.0.1`，不对外。

```
GET  /              可视化界面
GET  /health        报活（mode / 规则数 / 最近触发 / 运行时长）
GET  /api/rules     整张规则表（原始 JSON）
GET  /api/procs     正在跑的进程名（去重）
POST /api/save      整表保存 {"rules":[...]} → 写盘并立刻生效
POST /api/try       试跑 {"id":"规则id"}
GET  /reload        重读磁盘上的规则表
```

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
| `when.type` | `process-start` / `process-stop` | 启动 / 退出 |
| `when.name` | exe 名，不分大小写 | **多个用 `\|` 分隔**：`"node.exe\|python.exe"` |
| `when.cmdlineHas` | 命令行必须含这个子串 | **多实例进程必填**。`node.exe` 往往有好几份（网关、代理、各种服务），只看名字会全都误触发 |
| `when.fireOnStart` | 监听起来时若目标已在跑，补触发一次 | 监听通常比目标晚起几秒，不勾就抓不到"开机那一次" |
| `then[].type` | `run` / `poke-guard` / `log` | 命令 / 叫醒本机守护 / 只记一行 |
| `then[].cmd` | 命令数组 | 支持 `{pyw}`、`{here}` 占位符 |
| `debounceSec` | 同一条规则多少秒内不重复 | 默认 30，防止一次操作触发一串 |

### 三种动作

- **`log`**：只往 `logs/events.log` 写一行。最安全，用来先确认"规则真的被触发了"。
- **`run`**：起一条命令（脱离父进程，不会因为监听退出而被带走）。
- **`poke-guard`**：打个 HTTP 请求叫醒另一个本机程序（默认端口 `47322`）。
  这是给"已经有一个常驻巡检进程"的场景准备的。**没装那个守护也没关系**——它只会在日志里写"没回应"，不会报错。

---

## 它是怎么做到的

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

**2. WMI 的并发订阅有配额。** 本机实测上限 5 个。但**这几乎不影响你**——要分清两件事：

| | 占配额吗 |
|---|---|
| 加一条规则（多挂一盏铃） | **不占**。订阅是"所有进程的启动/退出"的全局粗筛，回来后再用规则精细匹配，挂 100 条也只占 1 份 |
| 加一类新事件（文件变化、USB 插入…） | 占 1 份 |

本工具自己只用 2 份（启动 1 + 退出 1）。

**3. 报"配额违规"先怀疑自己。** 如果你反复重启监听，而旧订阅没被取消，会在 WMI 服务里堆积，把 5 个挤满——症状是"明明没人用，却一个订阅都建不起来"。本工具已经处理了这点（按事件类型各一份 + 重载前先 `Cancel`）。道理对所有"订阅型"服务都成立：**先检查自己有没有泄漏，再怪系统。**

**4. `node.exe` 这类多实例进程，不写 `cmdlineHas` 一定误触发。** 只看名字分不出是哪一个。

**5. 60 秒没事件是正常的。** `NextEvent(60000)` 超时就继续等，代码里专门把它当"一切正常"。别看到"已超时"以为挂了。

**6. 常驻进程不要从"某个命令会话"里起。** 很多执行环境会在命令结束时回收整棵进程树，看起来像"刚起来就没了"。真实部署时交给系统自启 / 任务计划 / 你已有的启动器。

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
requirements.txt
logs/events.log     运行日志（自动创建，已 gitignore）
```

状态文件（心跳 / 停止标志）默认放在脚本目录；如果 `~/.openmausbot` 存在则放那里（历史兼容）。可用 `EVT_STATE_DIR`、`EVT_LOG`、`OMB_EVENTS`、`OMB_EVT_API` 覆盖。

## License

MIT
