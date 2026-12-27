# GitHub App 注册与安装核对

[管理员使用向导](../../../apps/github-use/REGISTER.md) · [账号与应用边界](../goals/github-use.md) · [离线测试](../../../apps/github-use/test_register.py)

## 从 DevOps 设置接入

[管理台绑定](../../../apps/github-use/REGISTER.md#devops)使用站点独立的 broker。浏览器只访问 GitHub 和 DevOps。GitHub 统一回到已登记来源的 `/github/callback`，由管理台恢复原会话后向 broker 发起控制请求。首次创建时由 broker 生成私有 App 的 Manifest 并完成注册码交换，私钥和客户端密钥只落在其私有目录。已有 App 可以预先配置。

内置模式为每个所有者独立登记私有 App 和安装。原来保存在站点根目录的注册继续有效，新增授权按[私有目录布局](../../../apps/github-use/REGISTER.md#managed)独立存放。站点内共享受保护的状态，同版本的 Manager 可以接续回调。升级前发起的旧流程须重新开始。每个流程以不可复用的 state、原会话与已固定的回调来源关联，十分钟过期。安装编号只作候选，通过 PKCE 和 GitHub 身份核验安装、所有者及其数字 ID。确认后不保存用户令牌。审批未通过、回调过期或取消均不可覆盖其他授权。

内置服务的控制身份使用 `app_status` 查看授权摘要，`app_start` 新增个人或指定组织，带 `id` 继续该项，`app_finish` 按会话完成，`app_disconnect` 仅断开指定 `id`，保留注册和 GitHub 安装。状态不返回仓库列表。[独立外置 broker](../../../apps/github-use/README.md#外接独立-broker) 保留其显式配置的范围与接口。

只读身份传 `owner/repo` 给 `app_access`。按所有者定位，再核验该仓库的实际安装和可读性。新绑定按 GitHub 安装范围动态核对，旧绑定保留原有仓库交集上限直到主动重新授权。取件时再次校验，按目标仓库申请短期只读令牌。账号不匹配、目标未覆盖、断开和上游不可用需区分。不得轮试无关授权或通过换名继承旧权限。

## 独立本机向导的入口与会话

`register.py` 是受信管理员独立执行的本地程序。OIC 不发布注册动作，常驻 broker 不托管注册回调。每次启动只绑定 IPv4 回环随机端口，使用随机路径、独立浏览器 Cookie、一次性注册 state 和本地表单校验值。30 分钟到期，完成后关闭服务。禁止在公网、通用代理或不可信共享主机运行。

| 流程 | 信任依据 | 效果 |
| --- | --- | --- |
| 本地开始 | 精确匹配的 Host、直接浏览器访问、未发放会话 | 发放仅限本次路径的 HttpOnly、SameSite=Lax Cookie |
| GitHub 注册 | 一次 POST 表单，目标由合法账号类型和登录名构造 | 传递[公开 Manifest 参数](https://docs.github.com/en/apps/sharing-github-apps/registering-a-github-app-from-a-manifest)，应用为私有，不申请写入、事件或个人登录 |
| 注册回调 | 同一浏览器 Cookie、未过期且未用过的 state、唯一 code | 仅向 GitHub API 发起一次[注册码交换](https://docs.github.com/en/rest/apps/apps#create-a-github-app-from-a-manifest)。核对所有者和权限后保存私钥与登记信息。立即跳转到无注册码的页面 |
| 安装 | 新标签页打开 GitHub 返回的合法应用短名所对应的固定安装入口 | 用户或组织管理员批准选定仓库或全部仓库。安装编号不从浏览器接收 |
| 本地确认 | 同一 Cookie、本机 Origin 和表单校验值 | 用应用 JWT 查询实际安装，核对仓库与权限。只有全部通过时生成服务配置 |

注册回调只用于 [Manifest 注册过程](https://docs.github.com/en/apps/sharing-github-apps/registering-a-github-app-from-a-manifest)。不设置永久的安装回调、个人 OAuth 回调或 Webhook URL。页面禁用缓存、脚本和框架嵌入，不加载外部资源。服务不记录请求、注册码、各项凭据、上游响应或异常详情。临时浏览器链接仅供管理员本人使用。

## 安装核对与交付

登记信息记录 GitHub 返回的应用和所有者数字 ID、账号类别、GitHub App 短名、客户端标识以及预定目标。私钥仅在本机签发 JWT。客户端密码和 Webhook 密钥不持久化。私有输出目录必须位于仓库外，保留已生成文件，禁止覆盖。

1. [查询指定仓库的安装](https://docs.github.com/en/rest/apps/apps#get-a-repository-installation-for-the-authenticated-app)，校验 App ID、所有者 ID、登录名、账号类别和安装未暂停。接受 `repository_selection` 为 `selected` 或 `all`。安装权限必须与声明相符。只读元数据是基础项，Contents 只读，Actions 仅显式启用时只读。
2. `--repos` 必须包含同一所有者的 1 至 100 个不同仓库。核实每个仓库均由同一安装覆盖，即使安装模式为 `all` 也要验证。上限仅适用于向导输入，GitHub 安装可以覆盖更多仓库。核验失败时不交付服务配置，不返回清单外的仓库名。
3. 成功后生成独立安装主体 `site-release`、本机调用密钥和 DevOps 服务映射。只把 `--repos` 清单写入该主体的 `repositories`，禁止通配符。每次读取时，broker 先检查主体、仓库和动作，再为单个目标仓库和当前用途申请[短期安装令牌](https://docs.github.com/en/apps/creating-github-apps/authenticating-with-a-github-app/generating-an-installation-access-token-for-a-github-app)。未在白名单中的请求在申请令牌前拒绝。配置不会产生个人授权。
4. 中断后 `--resume` 从本机登记信息重新建立安装核对会话，不再创建 GitHub App。恢复期间仍须重新核验当前的 GitHub 安装。如果私钥尚未保存，不尝试重放注册码。

## 多仓部署与后续变更

同一个 App 和安装 ID 可供同一所有者下的多个部署使用。授权范围相同的部署可以共用主体。需要隔离时，分别配置主体 ID、密钥、仓库白名单、动作和服务映射。GitHub 安装范围、本站主体授权和调用用途同时生效。新增仓库或从 `selected` 切换到 `all` 不会自动更新已有主体。

扩展访问时，管理员先核对 GitHub 安装覆盖新仓库，再更新 `broker.json` 中获准主体的 `repositories`，通过 `resolve` 核验新仓库的预期提交。移除仓库或撤销安装后，后续请求必须拒绝。详见[管理员操作步骤](../../../apps/github-use/REGISTER.md#扩展到其他仓库)。

本机程序不会自动启动受管站点或远程转发密钥。迁移、回收、服务绑定与上线验证由站点管理员按其部署流程完成。
