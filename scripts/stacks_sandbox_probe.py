#!/usr/bin/python3
"""Proves, BEFORE anything is installed, that the sandbox lines in the two Stacks unit drafts really hold on this box.

Run from the repo root:   sudo /usr/bin/python3 scripts/stacks_sandbox_probe.py            (the Cloudflare pair)
                          sudo /usr/bin/python3 scripts/stacks_sandbox_probe.py tailnet    (the shared Tailscale machine pair)
What it does: lists every TCP listener and every unix socket on this machine right now, then makes three short throwaway
runs as shane: a control with no sandbox (to learn which of those really answer), then one per unit using that unit's
own [Service] sandbox lines read straight from the draft. In a sandboxed run, everything that answered in the control
must NOT answer, except the Stacks socket folder and the DNS resolver.
Changes nothing lasting: a temporary /run/stacks-probe-* socket folder is made and removed; nothing is installed.
"""
import json, os, re, socket, subprocess, sys, tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
KEYS = ("User|Group|NoNewPrivileges|CapabilityBoundingSet|ProtectSystem|ProtectHome|BindReadOnlyPaths|BindPaths|TemporaryFileSystem|PrivateTmp|"
        "PrivateDevices|ProtectKernelTunables|ProtectKernelModules|ProtectControlGroups|RestrictAddressFamilies|RestrictNamespaces|LockPersonality|"
        "IPAddressDeny|IPAddressAllow|InaccessiblePaths|UMask")
CHECK = open(os.path.join(HERE, "stacks_sandbox_check.py")).read()


PAIRS = {"cloudflare": ("stacks-public.service", "app", "cloudflared-stacks.service", "/run/stacks"),
         "tailnet": ("stacks-tailnet.service", "app-offline", "tailscaled-stacks.service", "/run/stacks-ts")}
PAIR = sys.argv[1] if len(sys.argv) > 1 else "cloudflare"
if PAIR not in PAIRS:
    sys.exit("usage: stacks_sandbox_probe.py [cloudflare|tailnet]")
APP_UNIT, APP_MODE, CONN_UNIT, REAL_DIR = PAIRS[PAIR]


def props(unit, sockdir):
    body = open(os.path.join(HERE, "..", "deploy", "systemd", unit)).read().split("[Service]")[1].split("[Install]")[0]
    out = [m.group(0) for m in re.finditer(rf"^(?:{KEYS})=.*$", body, re.M)]
    assert any(l.startswith("IPAddressDeny=") for l in out) and any(l.startswith("TemporaryFileSystem=/run") for l in out), unit
    assert any(REAL_DIR in l.split("=", 1)[1].split() for l in out if l.startswith("BindPaths=")), unit
    return [re.sub(re.escape(REAL_DIR) + r"(?![\w-])", sockdir, l) for l in out]   # the real folder does not exist yet: stand a temporary one in its place


def targets():
    tcp, unix, abstract = set(), set(), set()
    for line in subprocess.run(["ss", "-tlnH"], capture_output=True, text=True).stdout.splitlines():
        host, _, port = line.split()[3].rpartition(":")
        host = host.strip("[]").split("%")[0]
        tcp.add(("127.0.0.1" if host in ("0.0.0.0", "*") else "::1" if host == "::" else host, int(port)))
    for line in subprocess.run(["ss", "-xlH"], capture_output=True, text=True).stdout.splitlines():
        f = line.split()
        if len(f) > 4 and f[1] == "LISTEN":
            (abstract if f[4].startswith("@") else unix).add(f[4].lstrip("@"))
    return {"tcp": sorted(tcp), "unix": sorted(u for u in unix if u.startswith("/")), "abstract": sorted(abstract)}


def run(mode, t, p):
    print(f"\n=== {mode}: {len(p)} unit lines ===" if mode != "control" else "\n=== control (no sandbox) ===", flush=True)
    r = subprocess.run(["systemd-run", "--wait", "--pipe", "--quiet", *[a for l in p for a in ("-p", l)], "/usr/bin/python3", "-", mode, json.dumps(t)],
                       input=CHECK, capture_output=True, text=True)
    lines = r.stdout.splitlines()
    print("\n".join(l for l in lines if not l.startswith("JSON ")) + (("\n" + r.stderr.strip()) if r.stderr.strip() else ""), flush=True)
    return r.returncode, next((json.loads(l[5:]) for l in lines if l.startswith("JSON ")), None)


if os.geteuid() != 0:
    sys.exit("run me with sudo: system-level sandboxing is the thing being tested")
sockdir = tempfile.mkdtemp(prefix="stacks-probe-", dir="/run")
os.chown(sockdir, *[__import__("pwd").getpwnam("shane")[i] for i in (2, 3)]); os.chmod(sockdir, 0o750)
srv = socket.socket(socket.AF_UNIX); srv.bind(sockdir + "/probe.sock"); os.chmod(sockdir + "/probe.sock", 0o666); srv.listen(8)
try:
    t = targets(); t["probe"] = sockdir + "/probe.sock"
    t["unix"] = [u for u in t["unix"] if not u.startswith(sockdir)]  # our own stand-in socket is the one that MUST answer: judged separately
    c, alive = run("control", t, ["User=shane", "Group=shane"])
    if c != 0 or not alive or len(alive["tcp"]) < 10 or len(alive["unix"]) < 3:
        sys.exit("the control run did not find enough answering targets to make the test mean anything: stop and show Claude this output")
    alive["probe"] = t["probe"]
    a, _ = run(APP_MODE, alive, props(APP_UNIT, sockdir))
    k, _ = run("connector", alive, props(CONN_UNIT, sockdir))
finally:
    srv.close()
    for f in ("probe.sock",):
        try: os.unlink(os.path.join(sockdir, f))
        except OSError: pass
    os.rmdir(sockdir)
print(f"\ncontrol exit {c} | app exit {a} | connector exit {k}")
print("SANDBOX HOLDS" if (a, k) == (0, 0) else "SANDBOX DOES NOT HOLD: stop here, install nothing, and show Claude this output")
sys.exit(0 if (a, k) == (0, 0) else 1)
