# Loom OI Apps

公开、可复用的 OIApp 集合。当前已提供 [github-use 仓库读取包](apps/github-use/README.md)、[media-use 本地处理包](apps/media-use/README.md)、[model-use 推理包](apps/model-use/README.md)、[edge-use 网关管理包](apps/edge-use/README.md) 和 [build-use 构建节点](apps/build-use/README.md)，其余目录为目标布局。一个仓库可以独立构建、测试和发布多个包。用户按需安装应用，无须检出整个集合。

[目标与规范](docs/spec/README.md) · [独立推理、现场操作和媒体交付的联验](docs/spec/goals/inference-and-media.md) · [从第一次进游戏到复用感知和操作程序](docs/spec/goals/inference-and-media.md#wow)

## 构建和交付

本仓库的 [Registry 工作流](.github/workflows/registry.yml) 从触发提交读取运行文件，使用固定提交的公开 OI 打包工具，生成 Linux 和 Windows 的 amd64 包及摘要。新增应用或运行文件时同步维护[文件清单](scripts/registry/package.py)。构建无需访问私有仓库。

接收端需明确允许本仓库 main 分支的原生工作流（`native_registry_workflow`），再配置仓库变量 `LOOM_SERVER_HOST`。未配置接收端或推送的提交消息含 `[artifacts-only]` 时，仅保留 GitHub 构建产物，不向站点交付。

## 应用边界

| 目标路径 | 负责 | 单独验收 |
| --- | --- | --- |
| `apps/browser/` | 浏览器会话、页面操作与平台运行包 | 在只有 OIC 的设备装包，获准后打开测试页 |
| `apps/computer-use/` | 真实主机和虚拟桌面的[窗口、输入与接管](docs/spec/reference/computer-use.md) | [只给窗口和键鼠，一起盖桥并随时停手](docs/spec/goals/inference-and-media.md#bridge-control)。逐平台验收 |
| ↳ `device-media` 实例 | 复用同一驱动，单独授权采集、片段与播放 | [绑定独立音轨，核实实际播出与停声](docs/spec/reference/device-media.md) |
| `apps/edge-use/` | 管理公网和环境网关，按资源归属接管、变更和回滚 | [保留现有业务流量，独立运行或联动编排器](docs/spec/goals/edge-use.md) |
| `apps/model-use/` | 按用途对材料执行一次推理、提取、向量化或重排 | [未部署 One 和 RA 时仍能作有依据的判断](docs/spec/reference/model-use.md) |
| `apps/media-use/` | 对已有图片、声音、录像和作品加工、取证并准备播放 | [从片段追到原轨道和时刻，撤权后禁用](docs/spec/reference/media-use.md) |
| `apps/github-use/` | 按身份查询 GitHub 仓库和版本，向获准服务交付源码与产物 | [匿名、个人登录与持续授权分别验收](docs/spec/goals/github-use.md) |
| `apps/build-use/` | 在获准节点按本机配方构建指定提交，按任务交付制品 | [发现节点、断线重试、校验制品和取消](docs/spec/goals/build-use.md) |
| `apps/sandbox-admin/` | 隔离环境模板、实例、设备与卷绑定、快照、恢复和回收 | [两张桌面和一个共享环境](docs/spec/architecture/sandbox.md) |
| `apps/file-kit/` | 在已授权的 File Store 交换区读写文档 | 只读写目标目录，用回执交付生成文件 |
| `apps/docker-use/` | 通用 Docker 观察与明确授权的操作 | 诊断权限不隐含容器变更权。受管部署由唯一执行者修改 |
| `sandbox/`、`shared/` | 通用桌面镜像、GUI Bridge、参考 Viewer 与共用客户端代码 | 只发布应用实际需要的组件，移除特定账号、站点配置与业务客户端 |

[loom-oi](https://github.com/wyw-ai/loom-oi/tree/main/apps) 维护 OIC、OIS、官方基础包与协议。Browser 和 Windows Computer Use 的现行实现仍在那里。迁入时保留 App 身份，连同测试、平台构建、使用说明和 CI 一起转移。新仓通过同等验收后停掉原发布任务，每个包只保留一个发布来源。

共享目录、按 Session、Agent 或用户分配目录、归档和可选的 WebDAV 映射均归 [官方 Workspace](https://github.com/wyw-ai/loom-oi/tree/main/apps/workspace)。本集合不发布第二个 `workspace` 或 `session-storage`。接入 Workspace 的工具只操作当前获准的目录，不能要求模型传入身份或主机挂载路径。

## 增加一个应用

1. 判断代码能否公开分发，检查第三方依赖许可及敏感配置。整理通用接口，站点策略、专有安装材料与业务账户留在部署侧或受限仓库。
2. 在 `apps/<app-code>/` 交付 `app.yaml`、worker、测试、构建入口、使用说明与所需 Skill。沿用 [OI 应用协议](https://github.com/wyw-ai/loom-oi/blob/main/docs/spec/reference/app-runtime.md)，共用 SDK，不自建消息通路。
3. 在应用目录内维护部署要求、上游检查、候选验证和恢复办法。只用现有 OIC 的应用直接交付包。需要外部服务时单独固定其版本，需要桌面时声明能力并按授权申请或绑定。
4. CI 按受影响的应用与平台出包。共用组件变化时重测依赖者。包体和摘要供 OIC 安装，可选地发布到 Registry。容器镜像进入镜像仓库。组合作者选取已验版本组成 Bundle。

[Loom DevOps](https://github.com/wyw-ai/loom-devops-use) 统一编排受管部署。OIC 持有实际安装与 worker 生命周期。环境、安装、实例发布、访问授权和业务就绪逐项验收。单独安装一个 App 不要求运行管理台或维护 Agent。
