# build-use 的构建和制品接口

## Windows 构建机工具包

官方软件源 [loom-app-center](https://github.com/wyw-ai/loom-app-center) 中的 `loom/windows-builder` 声明能力要求。DevOps 在安装前检查 Git、Python、OIC、build-use 和 MSVC，按实际目标回读。站点适配器负责本机检查，可通过获准的 OIC 安装受管应用。构建配方、工作目录和并发配额仍由 build-use 校验。

验收使用独立 OIC 和独立工作目录。先确认未发布 build-use，再由商店按预览补齐，核对实例已发布、已连接、版本与可用能力。二次预览应全部复用。还应单独验证缺少本地安装器、设备离线和发布失败，不得因命令退出码为零就登记节点。具体构建还须按配方满足工具链、执行与制品回传要求。

[目标与验收](../goals/build-use.md) · [配置、安装和维护](../../../apps/build-use/README.md) · [参数定义](../../../apps/build-use/app.yaml)

## 发现与权限

调用方固定 OIS 部署身份，读取 `GET /api/v1/consumer/instances`。选择已就绪、来源符合预期的 `build-use` 实例。清单声明 `loom.build.v1`。通常以 `build-use` 同名运行，调用时在 `POST /api/v1/exec` 传目录给出的 `instance_ref`、`action`、`expected_source` 与 `arguments`，记录所选实例和目录提供的修订（如有）。需要继续原任务时，沿用原来源。目录缺失、离线或来源变化均不能据此认定任务失败。

工作进程要求 OIC 传入已固定的 `ois_instance_id`、`instance_ref` 和非匿名 `access_identity`。三者共同限定任务号、重试、日志和文件的可见范围。授权由 OIS 控制。对有 `build` 权限的身份开放该实例的全部配方，权限范围不同的仓库应分实例部署。

## 六个动作

| 动作 | 参数和结果 |
| --- | --- |
| `capabilities` | 传空对象。返回 `platform`（如 `windows/amd64`）、`tools`、`recipes`、`busy`、`capacity`、`enabled`。工具按当前 PATH 探测，实际版本和可用性由配方检查 |
| `build` | 传 `job_id`、`repository`、`recipe`、`commit`。提交为完整 40 位小写十六进制 Git SHA。异步返回任务回执 |
| `status` | 传 `job_id`，返回任务回执。断线后先查原任务 |
| `cancel` | 传 `job_id`，请求停止后返回当前回执。轮询 `status` 至终态。取消单次 OI 调用不会停止已接受的任务 |
| `logs` | 传 `job_id`，返回 `text`。取标准输出和错误合并后的末尾 64 KiB，按 UTF-8 解码。命令未启动时为空 |
| `read_artifact` | 传 `job_id`、`name` 和可选的 `offset`、`limit`。偏移从 0 起，以字节计。每次读取 1 至 196608 字节，默认 196608。`data` 是 Base64，偏移等于总长度时为空 |

## 同步与授权

构建节点先按配方核对仓库。仅当本机配置了 `fetch` 时，才会在新任务中从已绑定远端同步配方指定的跟踪分支，随后核对指定的 SHA 是否为授权引用当前指向的提交。消费端参数不能改变同步行为。重试已受理的任务不会重新同步源码。

绑定失效、跟踪引用为符号引用、传输失败和传输超时分别报告 `FETCH_REMOTE_MISSING`、`FETCH_REF_INVALID`、`FETCH_FAILED` 和 `FETCH_TIMEOUT`。失败时跳过构建，不把 Git 远端诊断写入可读取的日志。

## 回执与重试

任务号以 ASCII 字母或数字开头，后续可含字母、数字、点、下划线和短横线，最长 128 个字符。相同请求重试返回同一任务的当前回执。相同任务号更换任何构建参数返回 `JOB_CONFLICT`。满载时新任务返回 `NODE_BUSY`，无排队记录。`NODE_DISABLED` 和 `RECIPE_DENIED` 同样在受理前返回。

回执包含原四项参数、`state` 和 `artifacts`。状态从 `queued`、`running` 进入 `succeeded`、`failed` 或 `cancelled`。成功后每个制品有 `name`、`size` 和小写十六进制 `sha256`。文件名不含目录。接收方按实际解码字节数推进偏移，拒绝提前结束、重复或意外的文件、长度变化和摘要不符。

失败的 `error` 可区分提交不在授权范围（`COMMIT_DENIED`）、检出失败、执行超时、命令退出码、源码变更、输出不合规及工作进程中断。工作进程重启后首次读取未结束任务会记录 `WORKER_INTERRUPTED`。确认原进程已停止并复核现场后，确需重做时使用新任务号。
