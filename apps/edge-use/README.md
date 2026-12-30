# edge-use

同一份 OIApp 管理公网入口、环境网关或独立网关。运行在网关所在的 Linux Host，使用 Python 3.10+ 标准库。CLI 与 OIC 协议共用 `gateway.py` 和持久化的 SQLite 修订记录。调用不经过 RA 或 DevOps 也可完成。独立账本可在 Windows 上演练。

[配置与八个动作](../../docs/spec/reference/edge-use.md) · [接管验收](../../docs/spec/goals/edge-use.md)

Registry 工作流生成 Linux amd64 的 OIApp 包，只包含 `app.yaml`、`worker.py`、`gateway.py` 和 `adapters.py`。受限读取服务由主机独立配置和升级。更新应用不会覆盖主机适配器或重载网关。

## 先在空目录演练

把下列内容保存为本机私有的 `config.json`。替换 `state_dir` 为当前账户独占、可写且持久的绝对目录，一实例一目录。不要放到软件包或源码目录中。仅账本模式读取 `seed` 作为初始样本，不启动代理、不产生网络配置。

```json
{
  "gateway": "lab",
  "state_dir": "/var/lib/edge-use/lab",
  "seed": [
    {"kind":"route","id":"web","spec":{"host":"app.example","upstream":"group-a"}},
    {"kind":"listener","id":"management","spec":{"port":22},"protected":true}
  ],
  "local": {
    "owner": "operator",
    "actions": ["inspect","options","preview","apply","get_operation","rollback","traffic","diagnose"],
    "adopt": ["route/web"]
  }
}
```

从本目录执行。每次输入一份 JSON，查看预览返回的 changes、configuration_changed、expires_at 和 plan_ref。确认没有意外改动，再替换实际的计划引用。

```sh
edge() { python3 -B worker.py --config ./config.json "$1"; }
echo '{}' | edge inspect
echo '{"intent":"adopt"}' | edge options
echo '{"intent":"adopt","revision":0,"resources":[{"kind":"route","id":"web"}]}' | edge preview
echo '{"plan_ref":"plan-REPLACE","confirm":true}' | edge apply
echo '{"kind":"route","id":"web"}' | edge inspect
echo '{"revision":0}' | edge rollback
```

回滚也是计划，先核对再提交。计划有效期五分钟。已经提交的计划即使过期也可用原授权重读回执。看到 pending 时，先用 get_operation 复核。若因进程中断留下未决操作，使用相同授权和 plan_ref 重试 apply，按实际现场判断中断位置。对不明确的现场变化检查回执与原生服务，不能换一个计划强行重放。

## 接入已有网关

在新的实例目录使用固定的 `adapter` 替换上例中的 `seed`。网关配置和控制权限只在本机定义。生产主机建议使用本地受限 Unix socket，OIC 进程不必获得完整网关配置或系统服务控制权。

* `{"socket":"/run/edge-use/lab.sock"}` 连接已由主机管理员配置好的网关适配器。按连接启动 `python3 -I -B adapters.py /绝对路径/adapter.json`，通过标准输入与标准输出交换一份 JSON。Unix socket 及配置目录限已授权服务账户访问。适配器进程只需运行本机预先配置的驱动。禁止把该 socket 暴露到公网。
* `{"driver":"caddy","file":"/etc/caddy/Caddyfile","handlers":[{"matcher":"approved","host":"*.example.org","upstreams":["10.0.0.2:8080"]}]}` 识别 HTTPS 块内显式的命名 host 规则与单目标 reverse_proxy，按 handlers 顺序生成 https-1 等路由 ID。不要重新排序或将其他主机名复用到已登记的 ID。只读配置可以原地接管和释放。管理员要开放回源切换时，还需固定 `reload_unit`、`binary`、`probe` 和多个候选 upstream。完整提交原 spec，仅更换 upstream。站点校验、重载、探测与恢复能力须先在隔离环境验收。
* `{"driver":"nginx","file":"/srv/gateway/nginx.conf","hosts":["app.example.org"]}` 识别生成器标注的 Nginx 虚拟主机，仅纳管列入 hosts 的路由。上游池与监听器受保护，应用副本依旧由原生发布流程更新。适配器不向通用调用端开放任意 Nginx 配置写入。

以上适配器对已识别资源进行投影。未识别的规则保留在原配置内，投影不能代替主机完整清单。traffic 在未配置统计源时返回不可用，diagnose 的可读性不能证明公网请求能到达后端。策略引擎、证书签发、线路安装和任意网关配置语法不属于此次原地接管的已验证范围。

### 公网 Nginx 的多条回源线路

已有公网 Nginx 可显式设置 `public_proxy: true`，在 `hosts` 里逐一列出要接管的完整域名。若这些域名通过不同线路访问同一个服务，可以在首次接管前为 `adapter` 配置固定的回源名称。

```json
{
  "driver": "nginx",
  "public_proxy": true,
  "file": "/etc/nginx/sites-available/apps",
  "hosts": ["app.example.org", "api.example.org"],
  "origin": {
    "name": "apps-origin",
    "members": ["127.0.0.1:21001", "10.1.0.2:18080"]
  }
}
```

示例中 `route.spec.upstream` 始终指向 `apps-origin`。允许的地址填写在本机 `origin.members`，受保护的 `upstream.spec.members` 只展示当前配置中实际使用的成员。切换线路后，仅授权路由的身份仍能看到原归属，具有上游查看权限的身份可看到成员变化。配置指纹仍会改变，原先的预览必须重做。

同一投影中各域名、各路径的上游成员须一致。任一成员超出允许范围，或仅部分路径切换时，适配器拒绝投影。不同服务应使用各自的投影。省略 `origin` 时沿用 Nginx 中的地址或上游池名称。读取服务不切换线路、不重载 Nginx。

## Linux 一键安装受限读取服务

该步骤只安装网关侧的读取服务。已有服务账户、网关及 OIC 保留不动。由 OIC 单独运行四文件的应用包。部署时将本目录中经过校验的 `install_projection.py`、`adapters.py` 放在受信目录，参考 [Caddy 示例](examples/caddy.json) 或 [Nginx 示例](examples/nginx.json) 创建一份独立的本机配置。指定已存在的非 root Worker 账户、要读取的源文件及明确允许的主机名。读取服务名须为短小写前缀加 `-edge-adapter`。每个网关使用独立名称、socket 和状态目录。

在使用 systemd 的 Linux 主机执行。配置文件和脚本由 root 保管，源文件也必须属于 root，均不得允许组或其他用户写入。源文件采用普通文件且各级路径无符号链接。示例路径须替换成本站实际配置。所有命令均仅在指定网关主机上执行。

```sh
sudo /usr/bin/python3 -IB install_projection.py plan --config /etc/edge-use/public.json
sudo /usr/bin/python3 -IB install_projection.py install --config /etc/edge-use/public.json
sudo /usr/bin/python3 -IB install_projection.py check --config /etc/edge-use/public.json
```

先核对 plan 的指纹、资源数、安装路径和名称。install 会安装并启用独立的 systemd socket，逐次连接读取当次网关配置，通过本地协议检查返回的指纹和范围。校验通过时得到 `status=verified`。将返回的 adapter 对象放入 OIC 实例配置，在实际 Worker 身份下再验证 inspect。既有匹配安装重复执行仅校验。遇到同名异构内容或程序版本发生变化，脚本停止，不覆盖已有文件。原有监听器、网关、FRP 和 SSH 均不会被该安装脚本重启。

Unix socket 限定为账户独占。Worker 不持有原文件路径，读取服务使用 systemd 的 [LoadCredential](https://www.freedesktop.org/software/systemd/man/latest/systemd.exec.html) 按请求读取网关配置与投影范围，二者总量需小于 1 MiB。服务采用动态账户、私有网络、仅 Unix socket、只读系统目录和 8 秒运行上限。此模式支持不改变配置字节的原地接管和释放，禁止直接写入现场、切换回源或修改服务。安装前应确认本机的 [systemd.socket](https://www.freedesktop.org/software/systemd/man/latest/systemd.socket.html) 支持所需的按连接激活和触发速率限制。

## 通过 OIC 调用

首次部署参见[独立 OIC 接入、消费方配对和回退](OIC.md)。`prepare_oic.py` 与 `install_projection.py` 共用同一份配置，可离线生成独立服务清单和限定路由的调用方策略。

包需包含 `app.yaml`、`worker.py`、`gateway.py` 和 `adapters.py`。使用 OIC 提供的运行参数 config，保留 gateway、state_dir 和 adapter，添加下列授权。调用身份和实例引用请填入实际 OIS 授权值。没有 CLI 管理需求时省略 local。

```json
{
  "allowed_callers": [
    {
      "identity": "PAIRED_CALLER_IDENTITY",
      "instance_ref": "inst-EXAMPLE",
      "owner": "site",
      "actions": ["inspect","options","preview","apply","get_operation","rollback"],
      "kinds": ["route"],
      "keys": ["route/https-1"],
      "adopt": ["route/https-1"]
    }
  ]
}
```

OIC 的调用上下文必须同时命中唯一的 `access_identity` 与 `instance_ref`。使用前在 OIS 核对动作授权。初次查看可以只授予 inspect 和 options。kinds 和 keys 用于取交集，省略时不限制相应维度。若只委托指定资源，请务必填写 keys。adopt 缺省为空，仅控制接管，不能阻止在已有写入范围内创建新资源。相同 owner 表示同一管理域。不同授予主体不应复用 owner。protected 优先于归属，external 是未托管的保留值。

inspect 返回的 drift 表示现场相对上次确认的差异。遇到现场变化，核对实际修改者。原管理方释放资源并重新预览接管可以确认现在的配置，不要让第二个管理方覆盖原归属。接管时确认 configuration_changed=false，检查现有监听、配置指纹和真实流量。对原生服务的变更始终需要独立验证其业务影响。

## 测试

```sh
python3 -B -m unittest discover -s apps/edge-use -v
```

从仓库根目录执行。测试用临时网关、临时状态目录和单独的协议子进程，不连接生产实例。
