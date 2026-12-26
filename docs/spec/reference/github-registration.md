# GitHub App 注册与安装核对

[管理员使用向导](../../../apps/github-use/REGISTER.md) · [账号与应用边界](../goals/github-use.md) · [离线测试](../../../apps/github-use/test_register.py)

## 入口与会话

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
