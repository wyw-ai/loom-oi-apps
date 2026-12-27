#!/usr/bin/env python3
"""Prepare an isolated OIC for a gateway. Offline only. Never accepts a bearer token."""
import argparse
import hashlib
import json
from pathlib import Path
import re
import sys

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))
from install_projection import InstallError, check, validate

FILES = ("app.yaml", "worker.py", "gateway.py", "adapters.py")


def identifier(value):
    check(re.fullmatch(r"[a-z][a-z0-9_-]{0,62}", value), "invalid_identifier")
    return value


def stage(profile, host, gateway, dest):
    """Generate a fresh staging directory. Deployment is an explicit operator step."""
    validate(profile)
    host, gateway = identifier(host), identifier(gateway)
    user = profile["user"]
    home = f"/var/lib/{user}"
    unit = f"""[Unit]
Description=Dedicated OIC for edge-use on {host}
Wants=network-online.target
After=network-online.target

[Service]
User={user}
Group={user}
WorkingDirectory={home}
ExecStart=/opt/{user}/oic --config {home}/oic.yaml --non-interactive start --foreground
Environment=PYTHONDONTWRITEBYTECODE=1
Environment=PYTHONNOUSERSITE=1
Restart=on-failure
RestartSec=4
UMask=0077
NoNewPrivileges=yes
ProtectSystem=strict
ProtectHome=yes
ProtectKernelTunables=yes
PrivateTmp=yes
PrivateDevices=yes
CapabilityBoundingSet=
ReadWritePaths={home}
RestrictAddressFamilies=AF_UNIX AF_INET AF_INET6 AF_NETLINK

[Install]
WantedBy=multi-user.target
"""
    config = dict(version=1, local_only=True, state_dir=".oic", host=dict(id=host, name=gateway),
                  app_config={})
    startup = dict(gateway=gateway, state_dir=f"{home}/state",
                   adapter=dict(socket=f"/run/{profile['name']}.sock"))
    dest.mkdir(mode=0o700)
    (dest / f"{user}.service").write_bytes(unit.encode())
    (dest / "oic.yaml").write_bytes(json.dumps(config).encode())
    (dest / "startup.json").write_bytes(json.dumps(startup).encode())
    package = dest / "package"
    package.mkdir()
    digests = {}
    for name in FILES:
        content = (ROOT / name).read_bytes()
        digests[name] = hashlib.sha256(content).hexdigest()
        (package / name).write_bytes(content)
    return dict(user=user, host=host, gateway=gateway, sha256=digests)


def authorization(profile, instance, grant, owner, routes):
    """Bind one private OIS consumer to the selected subset of the local projection."""
    validate(profile)
    check(re.fullmatch(r"inst-[a-f0-9]{30}", instance), "invalid_instance")
    check(re.fullmatch(r"grant_[a-f0-9]{32}", grant), "invalid_grant_id")
    check(identifier(owner) != "external", "invalid_owner")
    adapter = profile["adapter"]
    if adapter["driver"] == "caddy":
        allowed = {"https-" + str(i+1) for i in range(len(adapter["handlers"]))}
    else:
        allowed = set(adapter["hosts"])
    check(len(set(routes)) == len(routes) and set(routes) <= allowed, "invalid_route")
    adopt = ["route/" + r for r in routes]
    keys = adopt or ["route/" + r for r in sorted(allowed)]
    actions = ["inspect", "options", "traffic", "diagnose"]
    if adopt:
        actions.extend(["preview", "apply", "get_operation", "rollback"])
    caller = dict(identity=f"paired:{grant}:{instance}", instance_ref=instance, owner=owner,
                  actions=actions, kinds=["route"], keys=keys, adopt=adopt)
    return {"edge-use": {"allowed_callers": [caller]}}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(required=True, dest="command")
    prepare = commands.add_parser("stage", help="create a new offline deployment directory")
    prepare.add_argument("--host", required=True)
    prepare.add_argument("--gateway", required=True)
    prepare.add_argument("--output", type=Path, required=True)
    policy = commands.add_parser("grant", help="print the app_config value, no credential needed")
    policy.add_argument("--instance", required=True, help="edge-use instance ref from OIS")
    policy.add_argument("--grant-id", required=True, help="consumer grant ID (not the token)")
    policy.add_argument("--owner", required=True)
    policy.add_argument("--route", action="append", default=[],
                        help="allow adoption of this projected route ID. Repeat as needed")
    for command in [prepare, policy]:
        command.add_argument("--config", type=Path, required=True, help="install_projection profile")
    args = parser.parse_args()
    try:
        profile = json.loads(args.config.read_bytes())
        if args.command == "stage":
            result = stage(profile, args.host, args.gateway, args.output)
        else:
            result = authorization(profile, args.instance, args.grant_id, args.owner, args.route)
        print(json.dumps(result, sort_keys=True))
    except (InstallError, TypeError, ValueError, KeyError, OSError) as exc:
        parser.error(str(exc) if isinstance(exc, InstallError) else "invalid profile or staging path")


if __name__ == "__main__":
    main()
