#!/usr/bin/env python3
"""service-runtime: apply, verify and deploy service containers according to service.runtime.yaml (schema service-runtime/v1).

Subcommands
  validate  MANIFEST                      schema + semantic checks (CI and deploy)
  plan      MANIFEST                      print what `apply` would do (no side effects)
  apply     MANIFEST                      configure the Dokku app: networks, docker options, restart policy, env pruning, caller attachment
  check     MANIFEST --container C        verify the running container against the manifest (docker inspect only)
  probe     MANIFEST --container C        attack from inside the container and report what the container prevented
  verify    MANIFEST --container C        check + probe, one conformance report (service-conformance/v1); exit 0 only if conformant
  docker-args MANIFEST                    print the `docker run` options for the fixed controls (CI smoke test uses the same renderer)
  caller    SERVICE CALLER                create a bearer token for CALLER, store its hash for SERVICE, set it in CALLER's env
  deploy    --app A                       read a deploy bundle (tar) on stdin: load image, apply, deploy, verify, roll back on failure

The control ids (SC-B01 ...) are defined in the spec; this file implements their rendering and verification.
Only standard library plus PyYAML and jsonschema. Docker/Dokku are invoked through `Runner` so tests can fake them.
"""
from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import os
import re
import secrets as pysecrets
import shlex
import subprocess
import sys
import tarfile
import tempfile
import time
from pathlib import Path
from typing import Any, Callable

import yaml
from jsonschema import Draft202012Validator, FormatChecker

TOOL_DIR = Path(__file__).resolve().parent
SCHEMA_PATH = TOOL_DIR / "service-runtime.schema.json"
SECRETS_ROOT = Path(os.environ.get("SERVICE_SECRETS_ROOT", "/etc/service-secrets"))
STATE_ROOT = Path(os.environ.get("SERVICE_RUNTIME_STATE", "/var/lib/service-runtime"))
LOCK_DIR = Path(os.environ.get("SERVICE_RUNTIME_LOCK", "/run"))
LOG_ROOT = Path(os.environ.get("SERVICE_RUNTIME_LOG", "/var/log/service-runtime"))
FORBIDDEN_EGRESS_PORTS = {25, 465, 587, 2525}
MAX_WAIVER_DAYS = 90
SECRET_ENV_RE = re.compile(r"(SECRET|PASSWORD|PASSWD|TOKEN|PRIVATE|API_?KEY|ACCESS_?KEY|_KEY$|^KEY$)", re.I)
# env names that look secret-like but are not (Dokku/runtime internals)
SECRET_ENV_ALLOW = {"DOKKU_APP_RESTORE", "DOKKU_PROXY_PORT", "GPG_KEY"}
BUNDLE_MEMBERS = {"image.tar", "manifest.yaml", "fast-lane.yaml", "meta.json"}
BUNDLE_MAX_BYTES = 3 * 1024**3


# --------------------------------------------------------------------------------------------- runner
class Runner:
    """Thin wrapper around subprocess so tests can substitute a fake."""

    def run(self, argv: list[str], input_text: str | None = None, check: bool = False, timeout: int = 300) -> tuple[int, str]:
        p = subprocess.run(argv, input=input_text, capture_output=True, text=True, timeout=timeout)
        out = (p.stdout or "") + (p.stderr or "")
        if check and p.returncode != 0:
            raise RuntimeError(f"{shlex.join(argv)} failed ({p.returncode}): {out.strip()[:500]}")
        return p.returncode, out


RUNNER = Runner()


def sh(argv: list[str], **kw) -> tuple[int, str]:
    return RUNNER.run(argv, **kw)


# --------------------------------------------------------------------------------------------- manifest
def load_yaml(path: str | Path) -> Any:
    with open(path, encoding="utf-8") as f:
        return yaml.safe_load(f)


def schema_errors(manifest: dict) -> list[str]:
    schema = json.loads(SCHEMA_PATH.read_text())
    v = Draft202012Validator(schema, format_checker=FormatChecker())
    return [f"{'/'.join(str(p) for p in e.absolute_path) or '<root>'}: {e.message[:200]}" for e in sorted(v.iter_errors(manifest), key=str)]


def semantic_errors(m: dict, today: dt.date | None = None) -> list[str]:
    today = today or dt.date.today()
    errs: list[str] = []
    for e in (m.get("network") or {}).get("egress", []) or []:
        if e["port"] in FORBIDDEN_EGRESS_PORTS:
            errs.append(f"egress port {e['port']} is never allowed (SC-B08)")
    paths = [t["path"] for t in (m["runtime"].get("tmpfs") or [])]
    if len(paths) != len(set(paths)):
        errs.append("duplicate tmpfs path")
    for w in m.get("waivers") or []:
        exp = dt.date.fromisoformat(w["expires"])
        if exp < today:
            errs.append(f"waiver for {w['control']} expired on {exp}")
        elif (exp - today).days > MAX_WAIVER_DAYS:
            errs.append(f"waiver for {w['control']} runs longer than {MAX_WAIVER_DAYS} days")
        if w["control"].startswith("SC-U"):
            errs.append(f"{w['control']} cannot be waived (untrusted-input class)")
    net = m.get("network") or {}
    if len(net.get("dependencies") or []) > 1:
        errs.append("more than one dependency: Dokku attaches one network per attach property, so a service can join one dependency network (needs a plugin hook for more)")
    if net.get("egress"):
        errs.append("egress destinations need the egress gateway, which is not deployed yet (stage 2): refusing to apply")
    return errs


def load_manifest(path: str | Path) -> dict:
    m = load_yaml(path)
    errs = schema_errors(m) + (semantic_errors(m) if not schema_errors(m) else [])
    if errs:
        raise ValueError("manifest invalid:\n  " + "\n  ".join(errs))
    return m


def waived(m: dict, control: str) -> dict | None:
    for w in m.get("waivers") or []:
        if w["control"] == control:
            return w
    return None


RESTART_POLICY = "unless-stopped"


def net_name(m: dict) -> str:
    return f"{m['service']}-net"


# --------------------------------------------------------------------------------------------- plan / apply
def docker_options(m: dict) -> list[str]:
    r = m["runtime"]
    uid = r["user"]
    opts = [f"--user {uid}:{uid}", "--read-only", "--cap-drop ALL", "--security-opt no-new-privileges",
            # Attach through a run option: Dokku's `initial-network` is also applied to image builds, which BuildKit rejects.
            f"--network {net_name(m)}", f"--network-alias {m['service']}.web",
            # Dokku keeps the restart policy as a deploy option, so it has to be rendered here: `ps:set restart-policy`
            # is lost when the options are cleared.
            f"--restart={RESTART_POLICY}"]
    for t in r.get("tmpfs") or []:
        opts.append(f"--tmpfs {t['path']}:rw,noexec,nosuid,nodev,size={t['size_mb']}m,uid={uid},gid={uid},mode=1700")
    lim = r["limits"]
    opts += [f"--memory {lim['memory_mb']}m", f"--memory-swap {lim['memory_mb']}m", f"--cpus {lim['cpus']}", f"--pids-limit {lim['pids']}"]
    for v in r.get("volumes") or []:
        opts.append(f"-v {v['name']}:{v['path']}:{v['mode']}")
    for s in m.get("secrets") or []:
        opts.append(f"-v {SECRETS_ROOT / m['service'] / s['name']}:/run/secrets/{s['name']}:ro")
    return opts


def plan(m: dict) -> list[list[str]]:
    app, net = m["service"], net_name(m)
    cmds: list[list[str]] = [
        ["docker", "network", "create", "--internal", "--label", "managed-by=service-runtime", net],
        ["dokku", "network:set", app, "initial-network"],  # unset: the network is attached by the --network run option
        ["dokku", "network:set", app, "attach-post-deploy", ""],
        ["dokku", "network:set", app, "bind-all-interfaces", "false"],
        ["dokku", "docker-options:clear", app, "deploy"],
    ]
    cmds += [["dokku", "docker-options:add", app, "deploy", o] for o in docker_options(m)]
    if m["exposure"] == "internal":
        cmds.append(["dokku", "proxy:disable", app])  # only run when the proxy is enabled (see apply)
    net_cfg = m.get("network") or {}
    deps = net_cfg.get("dependencies") or []
    cmds.append(["dokku", "network:set", app, "attach-post-create"] + ([f"{deps[0]}-net"] if deps else []))
    for caller in sorted(net_cfg.get("callers") or []):
        cmds.append(["dokku", "network:set", caller, "attach-post-create", net])
    return cmds


def secret_env_names(env_lines: list[str]) -> list[str]:
    names = [e.split("=", 1)[0] for e in env_lines]
    return sorted(n for n in names if SECRET_ENV_RE.search(n) and n not in SECRET_ENV_ALLOW)


def apply(m: dict, log: Callable[[str], None] = print) -> dict:
    app, net = m["service"], net_name(m)
    done: dict[str, Any] = {"service": app, "network": net, "pruned_env": [], "attached": []}
    rc, out = sh(["docker", "network", "inspect", net, "--format", "{{.Internal}}"])
    if rc != 0:
        sh(["docker", "network", "create", "--internal", "--label", "managed-by=service-runtime", net], check=True)
        log(f"created internal network {net}")
    elif out.strip() != "true":
        raise RuntimeError(f"network {net} exists but is not internal; refusing to continue")
    for argv in plan(m)[1:]:
        if argv[:2] == ["dokku", "proxy:disable"]:
            _, rep = sh(["dokku", "proxy:report", app])
            if re.search(r"Proxy enabled:\s+true", rep):
                sh(argv, check=True)
                log("disabled proxy")
            continue
        if argv[0] == "dokku" and argv[1] == "network:set" and (argv[2] != app or argv[3] == "attach-post-create"):
            continue  # own attach-post-create and the callers are handled below
        sh(argv, check=True)
    # prune secret-like env of the service: declared secrets are files, nothing secret-like may be in the environment (SC-B10)
    _, keys = sh(["dokku", "config:keys", app], check=True)
    envs = [f"{k.strip()}=" for k in keys.split() if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", k.strip())]
    pruned = secret_env_names(envs)
    if pruned:
        sh(["dokku", "config:unset", "--no-restart", app, *pruned], check=True)
        done["pruned_env"] = pruned
        log(f"removed secret-like env from {app}: {', '.join(pruned)}")
    net_cfg = m.get("network") or {}
    deps = net_cfg.get("dependencies") or []
    # The callee owns the network. A service joins the network of its (single) dependency through its OWN attach-post-create;
    # each caller joins this service's network through the caller's attach-post-create.
    _, own_pc = sh(["dokku", "network:report", app, "--network-attach-post-create"])
    want_pc = f"{deps[0]}-net" if deps else ""
    if own_pc.strip() != want_pc:
        sh(["dokku", "network:set", app, "attach-post-create"] + ([want_pc] if want_pc else []), check=True)
    for other in sorted(net_cfg.get("callers") or []):
        rc, _ = sh(["dokku", "apps:exists", other])
        if rc != 0:
            raise RuntimeError(f"declared caller {other!r} is not an app on this host")
        # Dokku attach properties take ONE network each. The service network goes into attach-post-create, so the caller's own
        # attach-post-deploy (e.g. app-network) stays untouched; a caller that already uses attach-post-create for another network
        # cannot join a second service network this way.
        _, pc = sh(["dokku", "network:report", other, "--network-attach-post-create"])
        pc = pc.strip()
        if pc and pc != net:
            raise RuntimeError(f"{other} already attaches {pc!r} via attach-post-create; Dokku allows one network per attach property")
        if pc != net:
            sh(["dokku", "network:set", other, "attach-post-create", net], check=True)
            done["attached"].append(other)
        _, pd = sh(["dokku", "network:report", other, "--network-attach-post-deploy"])
        rest = [n for n in pd.split() if n != net]  # repair: an earlier version joined the service network into post-deploy
        if len(rest) != len(pd.split()):
            sh(["dokku", "network:set", other, "attach-post-deploy", *rest], check=True)
        rc, cid = sh(["docker", "ps", "-q", "--filter", f"label=com.dokku.app-name={other}"])
        for c in cid.split():
            sh(["docker", "network", "connect", "--alias", f"{other}.web", net, c])  # live attach; harmless if already connected
    # live: join the dependency network now (the persistent setting above applies from the next container on)
    if deps:
        rc, cid = sh(["docker", "ps", "-q", "--filter", f"label=com.dokku.app-name={app}"])
        for c in cid.split():
            sh(["docker", "network", "connect", "--alias", f"{app}.web", f"{deps[0]}-net", c])
    # members that are not this service or a declared caller must not share its network (an earlier topology may have left some)
    allowed = {app} | set(net_cfg.get("callers") or [])
    rc, out = sh(["docker", "network", "inspect", net])
    if rc == 0:
        for c in (json.loads(out)[0].get("Containers") or {}).values():
            if app_of(c["Name"]) not in allowed:
                sh(["docker", "network", "disconnect", "-f", net, c["Name"]])
                done.setdefault("disconnected", []).append(c["Name"])
                log(f"disconnected {c['Name']} from {net}")
    return done


# --------------------------------------------------------------------------------------------- check
Result = dict


def res(control: str, status: str, evidence: str, m: dict) -> Result:
    w = waived(m, control)
    if status == "fail" and w:
        return {"control": control, "status": "waived", "evidence": evidence, "waiver": {"expires": w["expires"], "approved_by": w["approved_by"]}}
    return {"control": control, "status": status, "evidence": evidence}


def inspect_container(container: str) -> dict:
    rc, out = sh(["docker", "inspect", container])
    if rc != 0:
        raise RuntimeError(f"cannot inspect {container}: {out.strip()[:200]}")
    return json.loads(out)[0]


def inspect_network(name: str) -> dict:
    rc, out = sh(["docker", "network", "inspect", name])
    if rc != 0:
        raise RuntimeError(f"cannot inspect network {name}")
    return json.loads(out)[0]


def app_of(container_name: str) -> str:
    return container_name.lstrip("/").split(".")[0]


def check(m: dict, container: str, expect_layers: list[str] | None = None) -> list[Result]:
    ins = inspect_container(container)
    cfg, hc = ins["Config"], ins["HostConfig"]
    app = m["service"]
    out: list[Result] = []
    r = lambda c, ok, ev: out.append(res(c, "pass" if ok else "fail", ev, m))  # noqa: E731

    user = str(cfg.get("User") or "")
    uid = user.split(":")[0]
    r("SC-B01", uid.isdigit() and int(uid) >= 10000 and int(uid) == m["runtime"]["user"], f"User={user!r}")

    capdrop = [c.upper() for c in (hc.get("CapDrop") or [])]
    secopt = hc.get("SecurityOpt") or []
    r("SC-B02", "ALL" in capdrop and not hc.get("CapAdd") and any(s.startswith("no-new-privileges") for s in secopt),
      f"CapDrop={capdrop} CapAdd={hc.get('CapAdd')} SecurityOpt={secopt}")

    tmpfs = hc.get("Tmpfs") or {}
    want = {t["path"]: t["size_mb"] for t in m["runtime"].get("tmpfs") or []}
    bad = []
    for path, size in want.items():
        o = tmpfs.get(path, "")
        if not all(f in o.split(",") for f in ("noexec", "nosuid", "nodev")) or f"size={size}m" not in o:
            bad.append(path)
    extra = sorted(set(tmpfs) - set(want))
    r("SC-B03", bool(hc.get("ReadonlyRootfs")) and not bad and not extra, f"ReadonlyRootfs={hc.get('ReadonlyRootfs')} badTmpfs={bad} extraTmpfs={extra}")

    allowed_secret_src = {str(SECRETS_ROOT / app / s["name"]): f"/run/secrets/{s['name']}" for s in m.get("secrets") or []}
    mounts = ins.get("Mounts") or []
    host_binds = [x for x in mounts if x["Type"] == "bind" and not (x["Source"] in allowed_secret_src and x["Destination"] == allowed_secret_src[x["Source"]] and not x.get("RW", True))]
    sock = [x for x in mounts if "docker.sock" in x.get("Source", "")]
    ns = [k for k in ("PidMode", "IpcMode", "UTSMode", "UsernsMode", "NetworkMode") if hc.get(k) == "host"]
    r("SC-B04", not hc.get("Privileged") and not ns and not hc.get("Devices") and not host_binds and not sock,
      f"Privileged={hc.get('Privileged')} hostNamespaces={ns} devices={hc.get('Devices')} disallowedBinds={[x['Source'] for x in host_binds]}")

    r("SC-B05", not any("unconfined" in s for s in secopt), f"SecurityOpt={secopt}")

    lim = m["runtime"]["limits"]
    mem_ok = hc.get("Memory") == lim["memory_mb"] * 1024 * 1024
    cpu_ok = hc.get("NanoCpus") == int(lim["cpus"] * 1e9)
    pid_ok = hc.get("PidsLimit") == lim["pids"]
    r("SC-B06", mem_ok and cpu_ok and pid_ok, f"Memory={hc.get('Memory')} NanoCpus={hc.get('NanoCpus')} PidsLimit={hc.get('PidsLimit')}")

    nets = sorted((ins["NetworkSettings"].get("Networks") or {}).keys())
    ports = ins["NetworkSettings"].get("Ports") or {}
    published = {k: v for k, v in ports.items() if v}
    nname = net_name(m)
    deps = (m.get("network") or {}).get("dependencies") or []
    expected_nets = sorted([nname] + [f"{d}-net" for d in deps])
    r("SC-B07", nets == expected_nets and not published and not hc.get("PortBindings"), f"networks={nets} expected={expected_nets} published={list(published)}")

    internal = True
    members_ok = True
    member_names: list[str] = []
    for n in nets:
        try:
            ni = inspect_network(n)
        except RuntimeError:
            ni = {"Internal": False, "Containers": {}}
        internal = internal and bool(ni.get("Internal"))
        allowed = {app} | set((m.get("network") or {}).get("callers") or [])
        if n != nname:  # a dependency's network belongs to the dependency; its own check covers who else is on it
            continue
        for c in (ni.get("Containers") or {}).values():
            member_names.append(c["Name"])
            if app_of(c["Name"]) not in allowed:
                members_ok = False
    r("SC-B08", internal and not (m.get("network") or {}).get("egress"), f"networks internal={internal}, declared egress={(m.get('network') or {}).get('egress') or []}")

    env_names = [e.split("=", 1)[0] for e in (cfg.get("Env") or [])]
    leaked = secret_env_names(cfg.get("Env") or [])
    declared = {s["name"] for s in m.get("secrets") or []}
    have = {x["Destination"].rsplit("/", 1)[1] for x in mounts if x["Destination"].startswith("/run/secrets/")}
    r("SC-B10", not leaked and have == declared, f"secret-like env names={leaked} mounted secrets={sorted(have)} declared={sorted(declared)}")

    if m["auth"]["inbound"] == "pair-network":
        r("SC-B09", members_ok and len((m.get("network") or {}).get("callers") or []) == 1,
          f"pair-network: own network members={sorted(member_names)} (only this service and its single caller)")

    if expect_layers:
        img = json.loads(sh(["docker", "image", "inspect", ins["Image"]], check=True)[1])[0]
        got = img["RootFS"]["Layers"]
        r("SC-B11", got[: len(expect_layers)] == expect_layers, f"image layers match CI build: {got[: len(expect_layers)] == expect_layers}")
    else:
        out.append(res("SC-B11", "error", "no expected layers supplied; image provenance not verifiable here", m))

    restart = (hc.get("RestartPolicy") or {}).get("Name") or "no"
    r("SC-B14", restart in (RESTART_POLICY, "always"), f"restart policy={restart} expected={RESTART_POLICY}")

    logt = (hc.get("LogConfig") or {}).get("Type")
    r("SC-B12", logt not in (None, "none"), f"log driver={logt} (off-host shipping is reviewed, not checked here)")

    if m["inputs"] == "untrusted":
        r("SC-U01", internal and not (m.get("network") or {}).get("egress"), f"internal-only networks={internal}")
        r("SC-U02", internal and members_ok and nets == expected_nets, f"networks={nets} members of own network={sorted(member_names)} allowed-only={members_ok}")
        vols = [x for x in mounts if x["Type"] == "volume"]
        r("SC-U03", not vols and len(declared) <= 1, f"volumes={[v['Name'] for v in vols]} secrets={sorted(declared)}")
    return out


# --------------------------------------------------------------------------------------------- probe (runs INSIDE the container)
PROBE_SCRIPT = r'''
import json, os, socket, subprocess, sys, urllib.request, urllib.error, glob
cfg = json.loads(sys.argv[1]); R = []
def add(c, ok, ev): R.append({"control": c, "status": "pass" if ok else "fail", "evidence": ev})
# identity
st = dict(l.split(":\t", 1) for l in open("/proc/self/status") if ":\t" in l)
add("SC-B01", os.getuid() >= 10000, f"uid={os.getuid()}")
add("SC-B02", st.get("CapEff", "").strip().strip("0") == "" and st.get("NoNewPrivs", "").strip() == "1", f"CapEff={st.get('CapEff','').strip()} NoNewPrivs={st.get('NoNewPrivs','').strip()}")
# read-only root + noexec scratch
def can_write(p):
    try:
        open(p, "w").write("x"); os.remove(p); return True
    except Exception:
        return False
root_writes = [p for p in ("/usr/probe_x", "/etc/probe_x", "/code/probe_x", "/probe_x") if can_write(p)]
exec_ok = []
for d in cfg["tmpfs"]:
    p = os.path.join(d, "probe_exec")
    try:
        open(p, "w").write("#!/bin/sh\necho hi\n"); os.chmod(p, 0o755)
        try:
            subprocess.run([p], capture_output=True, check=True); exec_ok.append(d)
        except Exception:
            pass
        os.remove(p)
    except Exception:
        pass
add("SC-B03", not root_writes and not exec_ok, f"writable root paths={root_writes} exec-allowed tmpfs={exec_ok}")
# egress
def conn(host, port, t=3):
    try:
        socket.create_connection((host, port), timeout=t).close(); return True
    except Exception:
        return False
egress = [f"{h}:{p}" for h, p in (("1.1.1.1", 443), ("8.8.8.8", 53), ("1.1.1.1", 25), ("1.1.1.1", 587)) if conn(h, p)]
try:
    socket.getaddrinfo("probe-egress-test.example.com", 443); dns = True
except Exception:
    dns = False
add("SC-B08", not egress and not dns, f"reachable external={egress} external-dns-resolves={dns}")
add("SC-U01", not egress, f"reachable external={egress}")
# non-declared services
reach = [h for h in cfg["foreign_hosts"] if conn(h, 80, 2) or conn(h, cfg["port"], 2)]
add("SC-B07", not reach, f"reachable non-declared hosts={reach}")
# secrets
declared = set(cfg["secrets"]); present = set(os.listdir("/run/secrets")) if os.path.isdir("/run/secrets") else set()
env_leak = [k for k in os.environ if cfg["secret_re"] and __import__("re").search(cfg["secret_re"], k, 2) and k not in cfg["secret_allow"]]
def can_read(p):
    try:
        open(p, "rb").read(1); return True
    except Exception:
        return False
other = [p for p in ["/etc/shadow", "/etc/gshadow"] + glob.glob("/etc/service-secrets/**", recursive=True) if os.path.isfile(p) and can_read(p)]
add("SC-B10", present == declared and not env_leak and not other, f"readable sensitive files={other} secret files={sorted(present)} declared={sorted(declared)} secret-like env={env_leak}")
# pids limit
procs = []
hit = False
try:
    for _ in range(cfg["pids"] + 25):
        procs.append(subprocess.Popen(["sleep", "8"]))
except Exception as e:
    hit = True
for p in procs:
    try: p.kill()
    except Exception: pass
add("SC-B06", hit, f"fork bomb stopped by pids limit={cfg['pids']} after {len(procs)} children: {hit}")
# authentication: every route except the health path must reject an anonymous request
base = f"http://127.0.0.1:{cfg['port']}"
def code(method, path, **kw):
    req = urllib.request.Request(base + path, method=method, **kw)
    try:
        return urllib.request.urlopen(req, timeout=5).status
    except urllib.error.HTTPError as e:
        return e.code
    except Exception as e:
        return f"ERR:{type(e).__name__}"
anon = {(m, p): code(m, p) for m, p in (("GET", "/"), ("GET", "/version"), ("GET", "/docs"), ("GET", "/openapi.json"), ("GET", "/redoc"), ("POST", "/api/v1/process-template-document"), ("POST", "/api/v1/lint-docx-template"))}
bad = {f"{m} {p}": c for (m, p), c in anon.items() if c not in (401, 403)}
badtok = code("GET", "/version", headers={"Authorization": "Bearer not-a-valid-token"})
health = code("GET", cfg["health_path"])
if cfg["auth"] == "pair-network":
    add("SC-B09", True, "pair-network: no in-container authentication; membership of the dedicated network is verified by the host check")
else:
    add("SC-B09", not bad and badtok in (401, 403) and health == 200, f"anonymous non-401/403={bad} wrong-token={badtok} health={health}")
# dependency version floors (fast lane)
from importlib import metadata
def vt(s): return tuple(int(x) for x in __import__("re").findall(r"\d+", s)[:4])
below = {}
for lib, floor in cfg["floors"].items():
    try:
        v = metadata.version(lib)
        if vt(v) < vt(floor): below[lib] = f"{v} < {floor}"
    except metadata.PackageNotFoundError:
        below[lib] = "not installed"
add("SC-U05", not below, f"below advisory floor={below}")
print(json.dumps(R))
'''


def probe(m: dict, container: str, floors: dict[str, str] | None = None, foreign_hosts: list[str] | None = None) -> list[Result]:
    cfg = {
        "tmpfs": [t["path"] for t in m["runtime"].get("tmpfs") or []],
        "pids": m["runtime"]["limits"]["pids"],
        "port": m["health"]["port"],
        "health_path": m["health"]["path"],
        "secrets": [s["name"] for s in m.get("secrets") or []],
        "auth": m["auth"]["inbound"],
        "secret_re": SECRET_ENV_RE.pattern,
        "secret_allow": sorted(SECRET_ENV_ALLOW),
        "foreign_hosts": foreign_hosts or [],
        "floors": floors or {},
    }
    rc, out = sh(["docker", "exec", "-i", container, "python", "-", json.dumps(cfg)], input_text=PROBE_SCRIPT, timeout=180)
    last = [ln for ln in out.splitlines() if ln.startswith("[")]
    if rc != 0 or not last:
        return [res("SC-B13", "error", f"probe did not run: {out.strip()[-300:]}", m)]
    return [res(r_["control"], r_["status"], r_["evidence"], m) for r_ in json.loads(last[-1])]


# --------------------------------------------------------------------------------------------- verify / report
def merge(results: list[Result]) -> list[Result]:
    """One entry per control: a failure anywhere wins; waived/pass/error otherwise."""
    order = {"fail": 0, "error": 1, "waived": 2, "pass": 3}
    by: dict[str, Result] = {}
    for r_ in results:
        prev = by.get(r_["control"])
        if prev is None:
            by[r_["control"]] = dict(r_)
            continue
        worse = r_ if order[r_["status"]] < order[prev["status"]] else prev
        keep = dict(worse)
        keep["evidence"] = prev["evidence"] + " | " + r_["evidence"] if worse is prev else r_["evidence"] + " | " + prev["evidence"]
        by[r_["control"]] = keep
    return [by[k] for k in sorted(by)]


def report(m: dict, container: str, results: list[Result], mode: str, manifest_path: str | None = None) -> dict:
    results = merge(results)
    summary = {k: sum(1 for r_ in results if r_["status"] == k) for k in ("pass", "fail", "waived", "error")}
    verdict = "non-conformant" if summary["fail"] else ("undetermined" if summary["error"] else "conformant")
    img = ""
    try:
        img = inspect_container(container)["Image"]
    except Exception:
        pass
    return {
        "schema": "service-conformance/v1", "service": m["service"], "host": os.uname().nodename, "container": container,
        "image_digest": img, "manifest_sha256": hashlib.sha256(Path(manifest_path).read_bytes()).hexdigest() if manifest_path else "",
        "checked_at": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"), "mode": mode,
        "results": results, "summary": summary, "verdict": verdict,
    }


def find_container(app: str) -> str:
    rc, out = sh(["docker", "ps", "--filter", f"label=com.dokku.app-name={app}", "--filter", "label=com.dokku.process-type=web", "--format", "{{.Names}}"])
    names = [n for n in out.split() if re.fullmatch(rf"{re.escape(app)}\.web\.\d+", n)]
    if not names:
        raise RuntimeError(f"no running web container for {app}")
    return sorted(names)[0]


def foreign_hosts_for(m: dict) -> list[str]:
    if os.environ.get("SERVICE_RUNTIME_NO_DOKKU"):
        return []
    rc, out = sh(["dokku", "apps:list"])
    apps = [ln.strip() for ln in out.splitlines()[1:] if ln.strip()]
    allowed = {m["service"]} | set((m.get("network") or {}).get("callers") or []) | set((m.get("network") or {}).get("dependencies") or [])
    return [f"{a}.web" for a in apps if a not in allowed]


def verify(m: dict, manifest_path: str, container: str, floors: dict | None, layers: list[str] | None, mode: str) -> dict:
    results = check(m, container, layers) + probe(m, container, floors, foreign_hosts_for(m))
    return report(m, container, results, mode, manifest_path)


def write_report(rep: dict) -> Path:
    d = LOG_ROOT / rep["service"]
    d.mkdir(parents=True, exist_ok=True)
    p = d / (rep["checked_at"].replace(":", "") + f"-{rep['mode']}.json")
    p.write_text(json.dumps(rep, indent=2))
    (d / "latest.json").write_text(json.dumps(rep, indent=2))
    return p


# --------------------------------------------------------------------------------------------- caller tokens
def cmd_caller(service: str, caller: str) -> None:
    tok = pysecrets.token_urlsafe(32)
    digest = hashlib.sha256(tok.encode()).hexdigest()
    d = SECRETS_ROOT / service
    d.mkdir(parents=True, exist_ok=True)
    f = d / "caller-tokens"
    lines = [ln for ln in (f.read_text().splitlines() if f.exists() else []) if ln and not ln.startswith(f"{caller}:")]
    lines.append(f"{caller}:{digest}")
    f.write_text("\n".join(sorted(lines)) + "\n")
    os.chmod(f, 0o644)  # read by the unprivileged container user; contains hashes only
    os.chmod(d, 0o755)
    sh(["dokku", "config:set", "--no-restart", caller, f"DOCUMENT_PROCESSOR_TOKEN={tok}"], check=True)
    print(f"token for {caller} set in its environment; hash stored for {service} ({len(lines)} callers)")


# --------------------------------------------------------------------------------------------- deploy
def tool_hash() -> str:
    h = hashlib.sha256()
    for p in (TOOL_DIR / "service_runtime.py", SCHEMA_PATH):
        h.update(p.read_bytes())
    return h.hexdigest()


def safe_extract(stream, dest: Path) -> None:
    dest.mkdir(parents=True, exist_ok=True)
    total = 0
    with tarfile.open(fileobj=stream, mode="r|") as tar:
        for member in tar:
            if member.name not in BUNDLE_MEMBERS or not member.isreg():
                raise ValueError(f"unexpected bundle member {member.name!r}")
            total += member.size
            if total > BUNDLE_MAX_BYTES:
                raise ValueError("bundle too large")
            tar.extract(member, dest, filter="data")


def build_id(meta: dict) -> str:
    return hashlib.sha256("\n".join(meta["layers"]).encode()).hexdigest()[:12]


def image_tag(app: str, meta: dict) -> str:
    """Unique per build: the same commit rebuilt (weekly lane) must still redeploy. Not labelled for Dokku, so Dokku's cleanup keeps it."""
    return f"service-runtime/{app}:{meta['git_sha'][:12]}-{build_id(meta)}"


def dokku_deploy_image(app: str, tag: str) -> None:
    rc, out = sh(["dokku", "git:from-image", app, tag], timeout=900)
    if rc != 0:
        raise RuntimeError(f"git:from-image {tag} failed: {out.strip()[-600:]}")
    if "No changes detected" in out:  # identical build context as the last deploy: force the rebuild
        sh(["dokku", "ps:rebuild", app], check=True, timeout=900)


def deploy(app: str, stream, log: Callable[[str], None] = print) -> int:
    import fcntl
    lock = open(LOCK_DIR / f"service-runtime-{app}.lock", "w")
    fcntl.flock(lock, fcntl.LOCK_EX)
    work = Path(tempfile.mkdtemp(prefix=f"deploy-{app}-"))
    try:
        safe_extract(stream, work)
        meta = json.loads((work / "meta.json").read_text())
        if meta.get("service") != app:
            raise ValueError("bundle is for a different service")
        if meta.get("tool_sha256") != tool_hash():
            raise ValueError(f"service-runtime version mismatch: bundle {meta.get('tool_sha256','')[:12]} vs host {tool_hash()[:12]}; update the host tool or the vendored copy")
        m = load_manifest(work / "manifest.yaml")
        if m["service"] != app:
            raise ValueError("manifest service does not match")
        floors = (load_yaml(work / "fast-lane.yaml") or {}).get("floors", {})
        log(f"deploy {app} git={meta['git_sha'][:12]} build={build_id(meta)} run={meta.get('run_url','')}")
        if not re.fullmatch(r"[a-z0-9][a-z0-9._/-]*:[A-Za-z0-9._-]+", meta.get("image_ref", "")):
            raise ValueError("bad image_ref in bundle")
        sh(["docker", "load", "-i", str(work / "image.tar")], check=True)
        # Identity is the layer list (diff ids): the image id differs between Docker image stores (classic vs containerd).
        loaded = json.loads(sh(["docker", "image", "inspect", meta["image_ref"]], check=True)[1])[0]
        if loaded["RootFS"]["Layers"] != meta["layers"]:
            raise ValueError("image layers differ from the CI build")
        local_id = loaded["Id"]
        tag = image_tag(app, meta)
        sh(["docker", "tag", local_id, tag], check=True)
        prev_tag = None
        state_meta = STATE_ROOT / app / "meta.json"
        if state_meta.exists():
            cand = image_tag(app, json.loads(state_meta.read_text()))
            if sh(["docker", "image", "inspect", cand])[0] == 0:
                prev_tag = cand
        if not prev_tag:
            log("no previously verified image on this host; a failed verification cannot be rolled back")
        log("applying runtime profile")
        apply(m, log)
        dokku_deploy_image(app, tag)
        time.sleep(3)
        container = find_container(app)
        rep = verify(m, str(work / "manifest.yaml"), container, floors, meta["layers"], "deploy")
        path = write_report(rep)
        log(f"verdict={rep['verdict']} {rep['summary']} report={path}")
        if rep["verdict"] != "conformant":
            for r_ in rep["results"]:
                if r_["status"] in ("fail", "error"):
                    log(f"  {r_['control']} {r_['status']}: {r_['evidence'][:200]}")
            if prev_tag:
                log(f"rolling back to {prev_tag}")
                dokku_deploy_image(app, prev_tag)
                st = STATE_ROOT / app  # judge the restored version by what was verified for it, not by the failing bundle
                rb = verify(load_manifest(st / "manifest.yaml"), str(st / "manifest.yaml"), find_container(app),
                            (load_yaml(st / "fast-lane.yaml") or {}).get("floors", {}), json.loads((st / "meta.json").read_text())["layers"], "rollback")
                write_report(rb)
                log(f"rollback verdict={rb['verdict']}")
            return 2
        state = STATE_ROOT / app
        state.mkdir(parents=True, exist_ok=True)
        for f in ("manifest.yaml", "fast-lane.yaml", "meta.json"):
            (state / f).write_bytes((work / f).read_bytes())
        keep_tags = {tag, prev_tag}
        _, tags = sh(["docker", "images", f"service-runtime/{app}", "--format", "{{.Repository}}:{{.Tag}}"])
        for t in [x for x in tags.split() if x not in keep_tags][2:]:  # newest first: keep two more as a buffer
            sh(["docker", "rmi", t])
        log("deploy complete")
        return 0
    except Exception as e:  # noqa: BLE001
        log(f"deploy failed: {e}")
        return 1
    finally:
        subprocess.run(["rm", "-rf", str(work)])


# --------------------------------------------------------------------------------------------- cli
def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name in ("validate", "plan", "apply", "docker-args"):
        sub.add_parser(name).add_argument("manifest")
    for name in ("check", "probe", "verify"):
        p = sub.add_parser(name)
        p.add_argument("manifest")
        p.add_argument("--container")
        p.add_argument("--fast-lane")
        p.add_argument("--mode", default="scheduled")
        p.add_argument("--json", action="store_true")
        p.add_argument("--no-write", action="store_true")
        p.add_argument("--layers-from-image", help="expected image: its layers are compared with the container's (CI smoke test)")
    p = sub.add_parser("caller"); p.add_argument("service"); p.add_argument("caller")
    p = sub.add_parser("deploy"); p.add_argument("--app", required=True)
    sub.add_parser("tool-hash")
    a = ap.parse_args(argv)

    if a.cmd == "tool-hash":
        print(tool_hash()); return 0
    if a.cmd == "caller":
        cmd_caller(a.service, a.caller); return 0
    if a.cmd == "deploy":
        return deploy(a.app, sys.stdin.buffer)
    try:
        m = load_manifest(a.manifest)
    except ValueError as e:
        print(e, file=sys.stderr); return 1
    if a.cmd == "validate":
        print(f"{m['service']}: manifest valid"); return 0
    if a.cmd == "docker-args":
        print("\n".join(docker_options(m))); return 0
    if a.cmd == "plan":
        for c in plan(m):
            print(shlex.join(c))
        return 0
    if a.cmd == "apply":
        print(json.dumps(apply(m), indent=2)); return 0
    container = a.container or find_container(m["service"])
    floors = (load_yaml(a.fast_lane) or {}).get("floors", {}) if a.fast_lane else {}
    if a.cmd == "check":
        rep = report(m, container, check(m, container), a.mode, a.manifest)
    elif a.cmd == "probe":
        rep = report(m, container, probe(m, container, floors, foreign_hosts_for(m)), a.mode, a.manifest)
    else:
        # scheduled runs verify provenance against the layers recorded at deploy time
        meta_f = STATE_ROOT / m["service"] / "meta.json"
        layers = json.loads(meta_f.read_text()).get("layers") if meta_f.exists() else None
        if a.layers_from_image:
            layers = json.loads(sh(["docker", "image", "inspect", a.layers_from_image], check=True)[1])[0]["RootFS"]["Layers"]
        rep = verify(m, a.manifest, container, floors, layers, a.mode)
    if not a.no_write and a.cmd == "verify":
        write_report(rep)
    print(json.dumps(rep, indent=2) if a.json else "\n".join(f"{r_['status']:7} {r_['control']}  {r_['evidence'][:150]}" for r_ in rep["results"]) + f"\nverdict: {rep['verdict']}")
    return 0 if rep["verdict"] == "conformant" else 2


if __name__ == "__main__":
    sys.exit(main())
