# Loom OI Apps

公开、可复用的 OIApp 集合。**目前是目标布局，应用源码尚未迁入。** 一个仓库可以独立构建、测试和发布多个包。用户按需安装应用，无须检出整个集合。

## 应用边界

| 目标路径 | 负责 | 单独验收 |
| --- | --- | --- |
| `apps/browser/` | 浏览器会话、页面操作与平台运行包 | 在只有 OIC 的设备装包，获准后打开测试页 |
| `apps/computer-use/` | 真实主机和虚拟桌面的屏幕、窗口、输入、音频与接管 | 逐平台报告实际动作。截图可用不代表支持音频或远控 |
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

[Loom DevOps](https://github.com/wyw-ai/loom-devops-use) 统一编排受管部署。OIC 持有实际安装与 worker 生命周期。环境、安装、Service 发布、访问授权和业务就绪逐项验收。单独安装一个 App 不要求运行管理台或维护 Agent。
