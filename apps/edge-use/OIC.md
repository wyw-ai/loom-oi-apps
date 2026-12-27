# 将现有网关交给独立 OIC

每台网关各准备一个独立 Linux 账号、一个全新的 OIC Host ID、一个独占状态目录。公网入口与环境侧均可按相同步骤安装。网关进程继续处理流量，OIC 只启动 edge-use。示例适用于 systemd、Python 3.10+ 和支持实例自动发布的 OIC / OIS。先记录原有业务探测、监听和网关服务状态，确认新账号、目录、服务名、Host ID 均未使用。不要覆盖任何已有 OIC。

## 准备只读投影

在受信任的发布目录中执行。用 [Caddy](examples/caddy.json) 或 [Nginx](examples/nginx.json) 作为模板，把经过审核的匹配项、配置文件和专用用户写入独立的 root 管理文件，例如 `/etc/edge-use/public.json`。不将整份配置或密钥交给 OIC。示例用户为 `edge-use`，另一个用户须同步修改下面的路径和服务名。用 root 在新机执行一次账号初始化。

```sh
useradd --system --home-dir /var/lib/edge-use --no-create-home --user-group --shell /usr/sbin/nologin edge-use
install -d -m 0700 -o edge-use -g edge-use /var/lib/edge-use /var/lib/edge-use/state
profile=/etc/edge-use/public.json
python3 -IB install_projection.py plan --config "$profile"
```

核查 `changes`、资源数、指纹及实际适配器类型后，继续安装投影。此配置只授权读取投影，所有权登记不会写回 Caddy 或 Nginx。

```sh
python3 -IB install_projection.py install --config "$profile"
python3 -IB install_projection.py check --config "$profile"
python3 -IB prepare_oic.py stage --config "$profile" --host gw-public-01 --gateway public-01 --output /opt/edge-use
```

`stage` 只在不存在的目录生成四个运行文件、初始 OIC 配置、运行参数、systemd 单元和标准输出中的文件摘要。它不访问 OIS、不安装二进制、不重启服务。安装人员须从受信任的版本源取得 OIC 并核对发布摘要。以下假设已验证的文件路径为 `/opt/releases/oic`。本例将包目录和启动参数对专用用户开放只读权限。

```sh
cd /opt/edge-use
chown root:edge-use . package package/* startup.json
chmod 0750 . package
chmod 0640 package/* startup.json
install -m 0755 /opt/releases/oic ./oic
install -m 0600 -o edge-use -g edge-use oic.yaml /var/lib/edge-use/oic.yaml
install -m 0644 edge-use.service /etc/systemd/system/edge-use.service
systemctl daemon-reload
systemctl enable --now edge-use.service
edge_oic() {
  sudo -n -u edge-use -H /opt/edge-use/oic --config /var/lib/edge-use/oic.yaml "$@"
}
edge_oic connect https://ois.example.org
```

先核对 `/.well-known/loom-oi` 中的实例 ID 与本站登记值。在受信任的管理员终端完成 OIC 提示的配对，核对 Host ID，管理 Action 和受信任管理 App 均留空。无需启用软件管理、Workspace、远程 shell 或设备委托。只在本次配对期间使用配对码，不保存到日志。核对 `edge_oic connections` 只有目标 OIS，再预览安装。

```sh
edge_oic install /opt/edge-use/package/app.yaml --run --name edge-use --input @/opt/edge-use/startup.json --dry-run
```

应当只安装一个包和一个同名实例。确认后执行同一命令并去掉 `--dry-run`，再执行 `edge_oic app inspect edge-use`，要求归属 local，ready、registered、autostart 均为 true。此时尚未设置 allowed_callers，任何 OI 调用都应被拒绝。

## 只给指定调用方授权

在 OIS 管理端核对每个实例的 Host、channel、app、package、动作来源以及 `@pairing` 访问方式。取真实的 `inst-…`，不要根据显示名猜测。多个 Host 可共用一次消费方授权，但每台 OIC 必须只绑定本机实例。

1. 由消费方调用 `POST /api/v1/consumer/pairings`，JSON 请求体为 `{}`。核对实例标识和 HTTPS 源，禁止跨站重定向。将 `device_code` 保留在消费方内存。
2. 管理员到同一 OIS 的 `verification_path` 进行批准。也可由管理员客户端调用 `POST /pair/{id}/approve`，仅提交 `user_code` 与 `instances` 数组。记录返回的 `grant_id`，它是授权记录标识。通过 `GET /api/v1/consumer/grants` 核实授权只包含预期的网关实例，未勾选其他工作区或管理器。
3. 消费方调用 `POST /api/v1/consumer/pairings/{id}/token`，请求体只含 `device_code`。将返回的 `access_token` 保存在消费方独占的 0600 普通文件。不要把它写进网关配置、App 参数、浏览器或日志。用该授权调用 `GET /api/v1/consumer/instances`，确认目标实例已就绪、动作来源与实例一致。向 OIS 发送请求时带上核准的 `Loom-Expected-Instance`，在配置中固定 OIS ID、Host ID 和实例引用。
4. 回到受信任的发布目录执行以下命令。传入实际授权 ID 与本机实例 ID，`--owner` 必须与调用方配置一致。

```sh
python3 -IB prepare_oic.py grant --config "$profile" --owner devops --instance "$INSTANCE_REF" --grant-id "$GRANT_ID"
```

命令只输出 `app_config` 字段的 JSON 值。先备份并保护已配对的 `/var/lib/edge-use/oic.yaml`，在该专用配置中将空的 `app_config: {}` 替换成 `app_config: <输出的单行 JSON>`。禁止覆盖已存在的授权项或丢弃配对信息。以原属主和 0600 权限原子替换，再执行 `systemctl restart edge-use.service`。只重启新建的 OIC 单元，业务网关不需要重载。用消费方执行 inspect，核对实际资源、指纹和所有者。投影决定能读取哪些内容。

默认仅有 inspect、options、traffic、diagnose。需要登记特定路由的归属时，针对已确认的路由重新生成策略并审核差异。例如 Caddy 第一项使用 `--route https-1`，Nginx 使用 `--route app.example.org`，多条路由可重复指定。生成的 keys 与 adopt 均限制为明确选中的路由，未列出的资源不可操作。Caddy 的 ID 与 handlers 顺序有关，调整投影前应先核对已有归属。只读投影不能改变原生网关配置。

在 DevOps 受信任站点配置的 `edge_oi` 中登记消费方与网关，角色和环境按实际填写。环境网关改用 `environment` 角色。由站点管理员另外决定谁能查看、关联、接管或归还。仅登记连接不转移归属。

```json
{
  "url": "https://ois.example.org",
  "instance_id": "ois_EXAMPLE",
  "grant_file": "/srv/devops/private/edge-consumer.grant",
  "gateways": {
    "public-01": {
      "host": "gw-public-01",
      "instance_ref": "inst-EXAMPLE",
      "owner": "devops",
      "roles": ["public"],
      "environments": ["example"]
    }
  }
}
```

## 核对和回退

核对 inspect 与选定网关一致，在 options 中只选择已批准的资源。预览接管后确认配置不变，再提交同一份预览。操作超时先通过 get_operation 核实结果，避免盲目重放。重新核对业务探测、指纹、监听和长连接。

退出托管时先由原调用方归还所管资源并解除关联，再撤销对应的 OIS grant。若多个网关共用 grant，先给保留的网关换发小范围授权并验证。只停止独立 OIC 单元和对应投影 socket，移除对应的专用 Host 登记。保留受限备份及状态目录用于审计，勿改动原生网关、业务线路或其他 Host。
