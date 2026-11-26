# 架构问答笔记：分层、接入层与进程模型

> 2026-11 与 Claude Code 逐层追问的知识点沉淀。配图页见 `docs/thinking/artemis-architecture-map.html`（本地浏览器打开即可渲染，每张图可复制 Mermaid 源码）；分层总纲见 `docs/thinking/ARCHITECTURE_CN.md`。

## 1. 为什么要这样分层

每一道缝对应一个**独立变化轴**或一个**不可信边界**：

- **接入层 ↔ 内核**：入口会长（CLI/Web/MCP/SDK，将来可能有第五个），执行逻辑不该跟着长。不切→ 各入口行为漂移。
- **编排 ↔ 智能体**：控制流（plan gate、validator 安全网、incident 恢复）才是产品差异化资产，独立在 `graph.py` 里加闸门不碰 agent。反证：Flash 复用同一批智能体、只换拓扑。
- **智能体 ↔ 工具**：工具一次编写、三处导出（LangChain / GenAI declaration / MCP tool）。`operator._available_device_actions()` 按 actuator manifest 裁剪，缺动作时 prompt 教学段同步消失。
- **工具 ↔ 设备执行**：设备是环境不是逻辑（adb/cloud/mock 走 factory）。这道缝换来两样东西：换云真机不改智能体；`make test` 无设备可跑（mock driver 从这里插入）。
- **记忆/基础设施横切**：上下文预算是长程任务第一约束，Pro/Flash 共享同一本账；provider 选择留在 config 不进代码。

更根本的一条：**每层是一次对不可信输出的收敛**——LLM 自由文本 → schema 校验 → 索引/坐标翻译 → XML/像素安全网 → executor，只有最后一层碰 adb。允许模型犯错，不允许错误落到真机。

自检标准：两个东西总是同时改，它们之间就不该有缝。

## 2. 接入层代码骨架

一句话：**四个适配器、两种进程拓扑、一个收敛点。**

- 收敛点 = `artemis/sdk/agent.py` 的 `Agent.run_task`（内部按 profile 分发 `get_graph()` / `FlashRunner`）。所有入口殊途同归到这里。
- **CLI**：`artemis/main.py` 兼容壳（首参非子命令自动插 `run`）→ `interfaces/cli/main.py`(typer) → `commands/` 一命令一文件。
- **MCP**：`base.py` FastMCP 单例；`server.py` 只做 import 注册 + 起传输；`tools/` 5 个工具；`notifiers/` 策略+组合（desktop/webhook/agentapi/file/script/composite）。
- **Web 控制台**：`apps/admin_console/server.py` 装 8 个 router + 尾部 SPA catch-all；业务在 `services/`（task_queue / device_stream / ipc）；持久层 `database/repositories/`；入口层自己也有干净小分层。
- **SDK 双轨**：嵌入式 `artemis/interfaces/sdk/`（顶层 re-export）；远程薄客户端 `packages/artemis-client/`（urllib JsonTransport → `/api/*`，零依赖，重活全留设备主机侧）。

代码气质：入口零业务（只做协议翻译+生命周期+子进程编排）；内核永远同一条路，无旁路。

## 3. 两种进程拓扑

"拓扑"= 谁在谁的肚子里。同一行 `Agent.run_task`，两种排法：

- **同进程**：嵌入式 SDK；CLI 本地兜底执行。简单、拿返回值；但会卡、会连坐、难强杀。
- **隔进程**：网页/MCP spawn worker；CLI 转包 daemon。不卡前台、崩溃隔离、可强杀；代价是靠文件系统当留言板（trace 目录、session id、取消条、通知）。

选型标准一条：入口自己有没有前台要守着。

## 4. 并发原语的真实用法（已扫码核实）

- **任务之间 = 进程**：内存大对象随进程回收、可强杀、全新状态零串扰。
- **任务内部 = 协程**：worker 进程自己是个小 asyncio 世界（agent.py 20 处 create_task、adb_driver 19 处）。协程不为并行而为等待不占坑；主体仍是串行状态机（一屏一动作）。
- **线程只在角落打杂**：全库约 20 个，职责固定——awake 心跳(4)、adb 隧道阻塞 socket、CLI 起 uvicorn、logger/data_engine 写盘队列。**没有一处用线程跑 agent 逻辑**。

口诀：边界放进程，边界内协程，异步够不着才补线程。

## 5. daemon（网页后台常驻）真相

- daemon 就是 `apps.admin_console.server` 本体（`daemon_client.spawn_daemon` detached 起它，日志进 `logs/daemon-{port}.log`）。
- 生命周期：**懒启动、住了不走**。CLI run 首次用到时自动 spawn；**无 idle 自杀**；只有 `artemis stop`（先 `/api/system/shutdown` 优雅 12s，再杀进程树）或 standalone 开关。
- 为什么必须常驻：设备锁裁判、队列调度器、worker 的 IPC 收报台。
- Windows 细节：故意用 `sys.executable -m` 起（不走 console shim），因为常驻进程锁住 `Scripts/artemis.exe` 会挡 `uv sync`——常驻身份的佐证。

## 6. 网页派活 vs CLI：同一命令，不同身份

- 网页 worker 命令 = `python -m artemis.main <goal> --profile … --session-id …`，与手敲 CLI 同一入口。差别是一批"工牌"env：`ARTEMIS_SESSION_ID`、`ARTEMIS_TASK_WORKER=1`、`QUEUE_TICKET`/`LOCK_SCOPE`、`ARTEMIS_IPC_PORT`、`ARTEMIS_TASK_INGRESS=frontend`。
- **反转**：人敲 `artemis run` 反而先试着转包给 daemon（`run.py:364` 起，仅 `ARTEMIS_TASK_WORKER=1` 的 worker 和 standalone 模式跳过）；daemon 不可用才自己跑。网页的 worker 因带 worker 标记，跳过转包防止套娃。
- 停止：取消条 → SIGTERM（worker 里翻译成 Ctrl+C 走优雅取消路径）→ 强杀。

## 7. MCP 不调 CLI

- MCP spawn 的是自家 `python -m mcp_server.background.task_runner --trace-id --conversation-id …`（自写 argparse → 直调 SDK 正门），不借 CLI。
- 不复用的理由：`--conversation-id`（跑完要沿 IDE 会话唤醒等待的 agent）、notifiers 全套、headless（CLI 的富终端输出/daemon 转包/参数猜测全不想要）。
- 依赖方向是反的：CLI 能拉起 MCP（`artemis mcp`），MCP 从不回call CLI。壳可各写各的，内核只有一份。

## 8. daemon 执行 vs MCP 执行

| 维度 | daemon | MCP |
|---|---|---|
| 排队 | 自建 FIFO + DB 台账 | 无队列，直接 `DeviceExecutionLock.reserve()` 全局号 |
| worker | CLI worker 模式 | 自家 background runner |
| 观测 | IPC → SSE → 浏览器实时流 | 写 trace 文件供 IDE 轮询；daemon 活着则蹭 `ARTEMIS_IPC_PORT` |
| 通知 | 无（人自己刷） | notifiers 拍醒 IDE 里睡着的 agent |
| 停止 | 自家管：取消条→SIGTERM→强杀 | 先试 stop_task_on_daemon，再按 PID 强杀 + 退号 |
| 死活 | await 子进程天然知道 | detached，靠 pid_is_alive + 45s 宽限 |

本质两差：**台账在不在自己身上**（daemon 记账型 vs MCP 转寄型）；**等待者是谁**（人会刷页 vs agent 会被叫醒）。
共存靠公共基础设施：`DeviceExecutionLock`（共享锁文件）与 `trace_store`（统一目录布局）都不走 daemon 的 HTTP。

## 9. 入口对 daemon 的态度一览

CLI run/batch＝主动用且顺手 spawn；网页后台＝它就是 daemon 本人；薄客户端＝100% 依赖；MCP＝干活不经过、观测与叫停顺路用；嵌入式 SDK＝完全不碰。

## 10. 设备占用：一机一任务

不同来源的任务（网页队列、MCP 派工、CLI 转包）在同一台手机上**同一时刻只有一个能碰它**，不分来源：

- **物理原因**：一屏一焦点一输入流，两个 agent 同戳会互相带偏——是正确性问题，不是效率问题。
- **机制**（`device_lock.py:78`）：**原子文件创建按设备序列号互斥**；网页/MCP/CLI 三条线最终都汇到同一把锁 + 同一套 FIFO ticket，跨来源先到先得，谁也绕不开。
- **持有期**：worker 从启动持锁到任务收尾（录屏、trace 写完）才放，中途不松手、不插队。

三个"但是"：

1. **多机即并行**：设备池 N 台 = N 条锁线互不相干；排队按设备分列，空闲机不受别队队头阻塞（`device_lock.py:673` 注释）。
2. **可全局严格串行**：`GLOBAL` lock scope（`device_lock.py:40`，"1 task globally across all devices"）供单账号/单隧道等特殊场景。
3. **锁带主机维度**：scope 取自 `ARTEMIS_ADB_ENDPOINT_ID`（`device_lock.py:86`），不同主机上的同序列号设备不会误互相排斥。

概念修正：锁管的是**任务**，不认识**用户**——多人多入口对同一台手机的所有提交最终排成一列。准确表述：**一机一次一任务；系统并行度 = 手机数；混排不插队。**
