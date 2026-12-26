"""One-time local setup for a private, read-only GitHub App installation."""
import argparse
from html import escape
import hmac
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import os
from pathlib import Path
import secrets
import sys
import time
from urllib.parse import parse_qs, urlsplit
import webbrowser

from github_read import API_HOST, LOGIN, Failure, app_jwt, https, matches, number, repository, require


SERVICE = "site-release"
HOME = "https://github.com/wyw-ai/loom-oi-apps"
LIFETIME = 30 * 60


def private_file(path, text):
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as file:
        file.write(text)


def save(path, data):
    private_file(path, json.dumps(data, indent=2) + "\n")


def validate(plan):
    owner = plan["owner"]
    require(matches(LOGIN, owner) and "--" not in owner and plan["type"] in ("User", "Organization"))
    repos = plan["repositories"]
    require(isinstance(repos, list) and 1 <= len(repos) <= 100)
    names = {repository(r) for r in repos}
    require(len(names) == len(repos) and all(r.startswith(owner.lower() + "/") for r in names))
    require(type(plan["actions"]) is bool and type(plan["port"]) is int and 1 <= plan["port"] <= 65535)
    if "app_id" in plan:
        number(plan["app_id"])
        number(plan["owner_id"])
        require(matches(r"[a-zA-Z0-9_.-]{1,128}", plan["client_id"])
                and matches(r"[a-zA-Z0-9][a-zA-Z0-9-]{0,99}", plan["slug"]))


def permissions(plan):
    result = {"contents": "read"}
    if plan["actions"]:
        result["actions"] = "read"
    return result


def read_only(plan, reply):
    granted = dict(reply["permissions"])
    require(granted.pop("metadata", "read") == "read" and granted == permissions(plan), "PERMISSIONS")


def convert(out, plan, code):
    """Exchange once. Keep only the PEM and non-secret registration metadata."""
    require(matches(r"[a-zA-Z0-9_-]{16,128}", code))
    reply = https(API_HOST, f"/app-manifests/{code}/conversions", post={})
    owner = reply["owner"]
    require(owner["login"].lower() == plan["owner"].lower() and owner["type"] == plan["type"], "OWNER")
    read_only(plan, reply)
    registration = dict(plan, app_id=reply["id"], owner_id=owner["id"],
                        slug=reply["slug"], client_id=reply["client_id"])
    validate(registration)
    pem = reply["pem"]
    require(pem.startswith(("-----BEGIN RSA PRIVATE KEY-----", "-----BEGIN PRIVATE KEY-----")))
    private_file(out / "app.pem", pem)
    save(out / "registration.json", registration)
    return registration


def activate(out, plan):
    """Pin the app, account ID, selected repositories and permissions using GitHub's API."""
    validate(plan)
    cfg = dict(app_id=plan["app_id"], private_key_file=str(out / "app.pem"),
               client_id=plan["client_id"], port=plan["port"])
    signed = app_jwt(cfg)
    repos = plan["repositories"]
    install = https(API_HOST, f"/repos/{repository(repos[0])}/installation", token=signed)
    account = install["account"]
    require(install["app_id"] == plan["app_id"] and account["id"] == plan["owner_id"]
            and account["type"] == plan["type"] and account["login"].lower() == plan["owner"].lower()
            and install["suspended_at"] is None, "OWNER")
    require(install["repository_selection"] in ("selected", "all"), "REPOSITORIES")
    read_only(plan, install)
    iid = number(install["id"])
    # Even an organization-wide installation must never make this reader list
    # unrelated repositories. Check only the service's declared subset.
    check = https(API_HOST, f"/app/installations/{iid}/access_tokens",
                  token=signed, post={"permissions": {"metadata": "read"},
                                      "repositories": [r.split("/")[1] for r in repos]})
    require(check["token"] and check["permissions"] == {"metadata": "read"}, "PERMISSIONS")
    inventory = https(API_HOST, "/installation/repositories?per_page=100", token=check["token"])
    actual = {repository(r["full_name"]) for r in inventory["repositories"]}
    require(inventory["total_count"] == len(repos) and actual == {repository(r) for r in repos},
            "REPOSITORIES")
    actions = ["status", "inspect", "resolve", "release", "archive", "release_asset"]
    if plan["actions"]:
        actions.append("artifact")
    key = out / "site-release.key"
    cfg["principals"] = [dict(id=SERVICE, installation_id=iid, key_file=str(key),
                              repositories=repos, actions=actions)]
    bindings = dict(base_url=f"http://127.0.0.1:{plan['port']}", services={SERVICE: {"key_file": str(key)}})
    private_file(key, secrets.token_urlsafe(32) + "\n")
    save(out / "bindings.json", bindings)
    save(out / "broker.json", cfg)


def form(plan, callback, state):
    destination = "https://github.com"
    if plan["type"] == "Organization":
        destination += "/organizations/" + plan["owner"]
    manifest = dict(name="Loom reader " + secrets.token_hex(4), url=HOME, public=False,
                    description="Read selected repositories for Loom deployments.",
                    redirect_url=callback, default_permissions=permissions(plan),
                    default_events=[], request_oauth_on_install=False)
    return (f'<form method="post" action="{destination}/settings/apps/new?state={state}">'
            f'<input type="hidden" name="manifest" value="{escape(json.dumps(manifest))}">'
            '<button>前往 GitHub 创建应用 ↗</button></form>')


STYLE = """
*{box-sizing:border-box}body{margin:0;font:16px/1.65 system-ui,sans-serif;color:#172e33;
background:#f3f6f6}main{margin:7vh auto;max-width:650px;padding:22px}header{font:600 13px monospace;
letter-spacing:1px;color:#186655;margin-bottom:22px}article{background:white;padding:clamp(20px,5vw,42px);
border:1px solid #d6e1e1;border-radius:16px;box-shadow:0 5px 25px #10292008}h1{font-size:25px;margin:0}
p{color:#425b61}ul{list-style:none;padding:12px 18px;border-radius:10px;background:#f2f7f6;
font:14px/1.8 monospace;overflow-wrap:anywhere}button,a{display:inline-block;
background:#126451;color:white;font:600 15px system-ui;padding:13px 19px;
border:0;border-radius:9px;cursor:pointer;text-decoration:none}a{background:#183137}
footer{font-size:13px;color:#526969;margin-top:20px}strong{color:#974022}
"""


def page(step, title, body):
    return (f'<!doctype html><html lang="zh-CN"><meta charset="utf-8">'
            f'<meta name="viewport" content="width=device-width,initial-scale=1">'
            f'<title>{title} · Loom</title><style>{STYLE}</style><main>'
            f'<header>LOOM / GITHUB &nbsp; {step}</header><article><h1>{title}</h1>{body}</article>'
            '<footer>仅在这台电脑上配置。请勿分享临时网址或密钥文件。</footer></main></html>').encode()


class Wizard(HTTPServer):
    def __init__(self, out, plan):
        validate(plan)
        super().__init__(("127.0.0.1", 0), Handler)
        self.out, self.plan = out, plan
        self.origin = f"http://127.0.0.1:{self.server_port}"
        self.prefix = "/setup/" + secrets.token_urlsafe(20) + "/"
        self.cookie = "loom_setup=" + secrets.token_urlsafe(32)
        self.state = None if "app_id" in plan else secrets.token_urlsafe(32)
        self.csrf = secrets.token_urlsafe(32)
        self.launched = self.done = self.failed = False
        self.deadline = time.monotonic() + LIFETIME
        self.timeout = 0.5

    def handle_error(self, *args):
        # The callback URL contains one-time material. Never log a request.
        pass

    def render(self, problem=""):
        p = self.plan
        repos = "<ul>" + "".join(f"<li>{escape(r)}</li>" for r in p["repositories"]) + "</ul>"
        if self.failed:
            return page("!", "注册未完成", "<p>请到 GitHub 的 Developer settings 检查应用是否已创建。"
                        "核对所有者、权限和网络后再重试。不要重复提交旧链接。</p>")
        if self.done:
            return page("3 / 3", "已核对安装并保存配置", repos +
                        "<p>回到终端，按说明启动 broker。应用授权独立于个人登录，"
                        "可在 GitHub 的安装设置中撤销。现在可以关闭本页。</p>")
        if self.state:
            kind = "组织" if p["type"] == "Organization" else "个人账号"
            perms = "仓库内容、元数据" + ("和 Actions 工件" if p["actions"] else "")
            return page("1 / 3", "创建私有 GitHub App",
                        f"<p>请确认在{kind} <b>{escape(p['owner'])}</b> 下创建，只读{perms}。</p>"
                        + repos + "<p>下一页可更改应用名称。点击 Create GitHub App 后，"
                        "GitHub 会自动返回本页。请在 30 分钟内完成。</p>"
                        + form(p, self.origin + self.prefix + "callback", self.state))
        url = f"https://github.com/apps/{p['slug']}/installations/new"
        return page("2 / 3", "在 GitHub 选择仓库",
                    "<p>推荐在 <b>Only select repositories</b> 中勾选下方仓库，可多选。"
                    "已有安装也可以覆盖更多仓库。点击 Install 后回到这里。</p>" + repos +
                    "<p>选择 All repositories 会给 GitHub App 整个账号的仓库读取权限。"
                    "本次 DevOps 连接只启用上面列出的仓库。</p>" +
                    f'<a href="{url}" rel="noopener noreferrer" target="_blank">打开安装页 ↗</a>'
                    f'<p><strong>{escape(problem)}</strong></p>'
                    f'<form method="post" action="{self.prefix}verify">'
                    f'<input type="hidden" name="csrf" value="{self.csrf}">'
                    '<button>安装完成，核对并保存</button></form>')


class Handler(BaseHTTPRequestHandler):
    timeout = 8

    def log_message(self, *args):
        pass

    def reply(self, status, body=b"", *, redirect=False, cookie=False):
        w = self.server
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Referrer-Policy", "no-referrer" if redirect else "same-origin")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Content-Security-Policy", "default-src 'none'; style-src 'unsafe-inline'; "
                         "base-uri 'none'; frame-ancestors 'none'; form-action 'self' https://github.com")
        if cookie:
            self.send_header("Set-Cookie", f"{w.cookie}; Path={w.prefix}; HttpOnly; SameSite=Lax; Max-Age={LIFETIME}")
        if redirect:
            self.send_header("Location", w.prefix)
        self.end_headers()
        self.wfile.write(body)

    def check(self):
        w = self.server
        require(self.headers.get_all("Host") == [w.origin[7:]] and time.monotonic() < w.deadline
                and not self.headers.get_all("Transfer-Encoding") and len(self.path) < 2048)
        if self.path == "/" and not w.launched and self.command == "GET":
            require(self.headers.get("Sec-Fetch-Site", "none") == "none" and not self.headers.get("Origin"))
            w.launched = True
            return False
        require(w.launched and self.path.startswith(w.prefix) and
                w.cookie in self.headers.get("Cookie", "").split("; "))
        return True

    def do_GET(self):
        w = self.server
        try:
            if not self.check():
                return self.reply(303, redirect=True, cookie=True)
            if self.path == w.prefix:
                return self.reply(200, w.render())
            parts = urlsplit(self.path)
            require(w.state and parts.path == w.prefix + "callback" and not parts.fragment)
            fields = parse_qs(parts.query, strict_parsing=True, max_num_fields=2)
            require(set(fields) == {"state", "code"} and hmac.compare_digest(fields["state"][0], w.state))
        except Exception:
            return self.reply(403)
        w.state = None  # Never exchange the same callback twice.
        try:
            w.plan = convert(w.out, w.plan, fields["code"][0])
        except Exception:
            w.failed = True
        self.reply(303, redirect=True)

    def do_POST(self):
        w = self.server
        try:
            require(self.check() and self.path == w.prefix + "verify" and "app_id" in w.plan
                    and not w.done and self.headers.get_all("Origin") == [w.origin]
                    and self.headers.get_content_type() == "application/x-www-form-urlencoded"
                    and len(self.headers.get_all("Content-Length", [])) == 1)
            length = int(self.headers["Content-Length"])
            require(0 < length <= 128)
            body = self.rfile.read(length).decode("ascii")
            require(hmac.compare_digest(body, "csrf=" + w.csrf))
        except Exception:
            return self.reply(403)
        try:
            activate(w.out, w.plan)
            w.done = True
            problem = ""
        except Failure as exc:
            problem = {"OWNER": "账户或应用不匹配，或安装已暂停。请检查安装设置。",
                       "PERMISSIONS": "请核对应用权限，只保留向导所需的读取权限。",
                       "REPOSITORIES": "请确保安装范围包含上面列出的所有仓库，再重试。"
                       }.get(exc.code, "还未找到有效安装。请确认已安装、仓库名正确，且组织已批准。")
        except Exception:
            problem = "未能保存配置。请检查网络、依赖与目录权限，已有文件不会被覆盖。"
        self.reply(200, w.render(problem))


def setup(args):
    out = args.out.expanduser().absolute()
    if os.name == "nt":
        # Windows Python versions supporting private os.mkdir(0o700) ACLs.
        require(sys.version_info >= (3, 12, 4) or (3, 11, 10) <= sys.version_info < (3, 12))
        require(not str(out).startswith("\\\\"))
    require(out.resolve() == out and all(not (p / ".git").exists() for p in out.parents))
    if args.resume:
        require(not (args.org or args.user or args.repos or args.actions or args.port))
        require(out.is_dir() and (out / "app.pem").is_file() and not (out / "broker.json").exists())
        require(os.name == "nt" or not out.stat().st_mode & 0o077)
        for item in ("app.pem", "registration.json"):
            require((out / item).resolve() == out / item)
        plan = json.loads((out / "registration.json").read_bytes())
        require("app_id" in plan)
    else:
        owner = args.org or args.user
        require(owner and args.repos)
        plan = dict(owner=owner, type="Organization" if args.org else "User",
                    repositories=[owner + "/" + r for r in args.repos],
                    actions=args.actions, port=8765 if args.port is None else args.port)
        validate(plan)
        out.mkdir(mode=0o700)
    return out, plan


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--org", help="GitHub organization login")
    group.add_argument("--user", help="GitHub personal account login")
    group.add_argument("--resume", action="store_true", help="Finish a previously registered app")
    parser.add_argument("--repos", nargs="+", help="Repository names without the owner prefix")
    parser.add_argument("--actions", action="store_true", help="Also request read-only GitHub Actions access")
    parser.add_argument("--out", type=Path, default=Path.home() / ".loom-github-use")
    parser.add_argument("--port", type=int, help="Port used later by the broker (default 8765)")
    parser.add_argument("--no-browser", action="store_true")
    args = parser.parse_args()
    try:
        from jwt.algorithms import RSAAlgorithm  # Check crypto support before creating any registration.
    except ImportError:
        raise SystemExit("请先执行 python -m pip install -r requirements.txt。") from None
    out = None
    try:
        out, plan = setup(args)
        with Wizard(out, plan) as wizard:
            url = wizard.origin + "/"
            print("请在本机浏览器完成设置", url, flush=True)
            if not args.no_browser:
                webbrowser.open(url)
            while not wizard.done and time.monotonic() < wizard.deadline:
                wizard.handle_request()
            if wizard.done:
                print('已保存。启动命令为 python -B broker.py --config "' + str(out / "broker.json") + '"')
                print("DevOps 的 LOOM_GITHUB_BINDINGS_FILE 指向", out / "bindings.json")
            else:
                raise SystemExit("向导已过期。已留存注册信息时使用 --resume 继续。")
    except KeyboardInterrupt:
        raise SystemExit("已结束。已留存注册信息时使用 --resume 继续。") from None
    except Exception:
        raise SystemExit("请检查账号、仓库短名和私有目录。新建时目录必须不存在且位于仓库外。") from None
    finally:
        # A cancelled registration should not block the next attempt. rmdir
        # succeeds only for our fresh, still-empty output directory.
        if out is not None and not args.resume:
            try:
                out.rmdir()
            except OSError:
                pass


if __name__ == "__main__":
    main()
