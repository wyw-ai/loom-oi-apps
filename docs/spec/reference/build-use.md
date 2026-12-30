# build-use 的构建和制品接口

<a id="handoff"></a>
## 制品交接

`build-use` 负责一个节点上的一次构建。站点负责把任务与应用及构建记录关联，按批准的来源、提交、平台、配方和预期文件校验结果。节点任务号只标识该执行，文件名只在该执行内定位输出。站点接收方按大小和 SHA-256 验证完整字节后才能登记可用制品。未完成传输、摘要不符或缺少平台时保留失败原因，不能生成可交付的成功结果。

Release 记录被选用的制品及依赖，不以分支、文件名或当前推荐替代固定版本。管理台与 Agent 从 DevOps 回查交付记录。重试分发无需重新构建，撤回单个分发目标也不应删除制品。节点只向原调用身份提供构建结果，不持有环境部署或公开分享权限。

验收用 PIE 区分构建成功、站点签收、公开下载与撤回。服务以目标环境运行的 Release 和健康为准。OIApp 与 Bundle 以 Registry 的平台回执和成员摘要为准。分发完成不代表任何设备已经安装，部署和分发均由站点另行编排。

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

<a id="versioned"></a>

## 版本化配方

本机配方设置 `versioned: true` 时，`build` 还必须带 `version`。普通配方不得附带该字段。版本为三段十进制数字字符串，每段 1 至 15 位且无前导零，例如 `2026.1230.1`。节点在本次子进程设置 `LOOM_BUILD_VERSION`，配方不能同时覆写此变量。版本保存在任务回执中，参与重复请求的一致性核对。调用方仍无法传入命令、任意环境变量或输出路径。

对于 Registry，站点核对节点、固定配方、提交、版本、交付文件名、大小和 SHA-256 后，再核验各平台内层 ZIP。它只将已验证制品放入候选区。后续上架需要独立确认，发布权限和设备更新授权均不随任务下发。

## Windows 构建进程

在 Windows 上从 PowerShell 7 启动构建节点后，直接调用 Windows PowerShell 的配方应加载对应版本的内置模块。仅排除继承路径中与 `pwsh.exe` 同目录的 `Modules`。保留其余搜索路径及顺序。配方显式配置 `PSModulePath` 时使用配方值，其他命令沿用原环境。验收核对签名检查等内置命令能正常加载，并确认子进程没有修改构建节点自身的环境。

## 同步与授权

构建节点先按配方核对仓库。仅当本机配置了 `fetch` 时，才会在新任务中从已绑定远端同步配方指定的跟踪分支，随后核对指定的 SHA 是否为授权引用当前指向的提交。消费端参数不能改变同步行为。重试已受理的任务不会重新同步源码。

绑定失效、跟踪引用为符号引用、传输失败和传输超时分别报告 `FETCH_REMOTE_MISSING`、`FETCH_REF_INVALID`、`FETCH_FAILED` 和 `FETCH_TIMEOUT`。失败时跳过构建，不把 Git 远端诊断写入可读取的日志。

## 回执与重试

任务号以 ASCII 字母或数字开头，后续可含字母、数字、点、下划线和短横线，最长 128 个字符。相同请求重试返回同一任务的当前回执。相同任务号更换任何构建参数返回 `JOB_CONFLICT`。满载时新任务返回 `NODE_BUSY`，无排队记录。`NODE_DISABLED` 和 `RECIPE_DENIED` 同样在受理前返回。

回执包含提交时的构建参数、`state` 和 `artifacts`。状态从 `queued`、`running` 进入 `succeeded`、`failed` 或 `cancelled`。成功后每个制品有 `name`、`size` 和小写十六进制 `sha256`。文件名不含目录。接收方按实际解码字节数推进偏移，拒绝提前结束、重复或意外的文件、长度变化和摘要不符。

失败的 `error` 可区分提交不在授权范围（`COMMIT_DENIED`）、检出失败、执行超时、命令退出码、源码变更、输出不合规及工作进程中断。工作进程重启后首次读取未结束任务会记录 `WORKER_INTERRUPTED`。确认原进程已停止并复核现场后，确需重做时使用新任务号。
