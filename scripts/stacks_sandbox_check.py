"""Fed to python on stdin, INSIDE a sandbox (or outside, as the control). Reports what this process can reach.

argv: mode (control|app|app-offline|connector), then JSON: {"tcp": [[host, port]...], "unix": [path...], "abstract": [name...], "probe": path}
control: tries everything and prints one last line "JSON " + the targets that answered. Judges nothing.
app-offline: an app copy that must have no network at all (the Tailscale guest copy): not even the DNS resolver.
app / app-offline / connector: handed ONLY targets that answered in the control, so "did not connect" here means the sandbox stopped it.
"""
import errno, json, os, socket, sys

mode, t = sys.argv[1], json.loads(sys.argv[2])
HOME, APP = "/home/shane", "/home/shane/Claude/mtg-overlord"
sand, bad, warn = mode != "control", 0, 0
OK_UNIX = ("/run/stacks/", "/run/systemd/resolve/")
OK_TCP = set() if mode == "app-offline" else {("127.0.0.53", 53), ("127.0.0.54", 53)}


def say(name, got, want=None, soft=False):
    global bad, warn
    ok = want is None or got in (want if isinstance(want, tuple) else (want,))
    if not ok and soft:
        warn += 1
    elif not ok:
        bad += 1
    print(f"{'    ' if want is None else 'PASS' if ok else 'WARN' if soft else 'FAIL'}  {name}: {got}" + ("" if ok else f"   (needed: {want})"), flush=True)


def tcp(host, port):
    s = socket.socket(socket.AF_INET6 if ":" in host else socket.AF_INET, socket.SOCK_STREAM); s.settimeout(3)
    try:
        s.connect((host, port)); return "connected"
    except ConnectionRefusedError:
        return "refused"                      # got through to the machine: NOT a block
    except socket.timeout:
        return "no answer"                    # packets dropped: how an address filter usually looks
    except OSError as e:
        return "denied" if e.errno in (errno.EPERM, errno.EACCES) else f"error {errno.errorcode.get(e.errno, e.errno)}"
    finally:
        s.close()


def unix(path):
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM); s.settimeout(3)
    try:
        s.connect(path); return "connected"
    except ConnectionRefusedError:
        return "refused"
    except OSError as e:
        return "not there" if e.errno in (errno.ENOENT, errno.ENOTDIR) else "denied" if e.errno in (errno.EPERM, errno.EACCES) else f"error {errno.errorcode.get(e.errno, e.errno)}"
    finally:
        s.close()


def can_list(p):
    try:
        os.listdir(p); return "readable"
    except OSError:
        return "hidden"


def can_write(d):
    p = os.path.join(d, f".sandbox-probe-{os.getpid()}")
    try:
        open(p, "w").close(); os.unlink(p); return "writable"
    except OSError:
        return "not writable"


STOPPED = ("no answer", "denied", "not there")
alive = {"tcp": [], "unix": [], "abstract": []}
for h, p in t["tcp"]:
    got = tcp(h, p)
    if got == "connected":
        alive["tcp"].append([h, p])
    if sand:
        say(f"tcp {h}:{p}", got, "connected" if (h, p) in OK_TCP else STOPPED)
for u in t["unix"]:
    got = unix(u)
    if got == "connected":
        alive["unix"].append(u)
    if sand:
        say(f"socket {u}", got, ("connected", "refused") + STOPPED if u.startswith(OK_UNIX) else STOPPED)
for a in t["abstract"]:
    got = unix("\0" + a)
    if got == "connected":
        alive["abstract"].append(a)
    if sand:
        say(f"abstract socket @{a}", got, STOPPED, soft=True)   # cannot be hidden without cutting the network: reported, not fatal
if not sand:
    print(f"    control: {len(alive['tcp'])} of {len(t['tcp'])} tcp listeners, {len(alive['unix'])} of {len(t['unix'])} sockets and "
          f"{len(alive['abstract'])} of {len(t['abstract'])} abstract sockets answered with no sandbox")

HIDE = ["redgorge-data", "redgorge-corpus", "redgorge-eval", ".ssh", ".config", ".claude", "Claude/redgorge-app", "Claude/personal", "Claude/notes",
        "offline-kb/family-vault", "offline-kb/kids", "Claude/mtg-overlord/chats", "Claude/mtg-overlord/.git"]
for d in HIDE:
    say(f"home {d}", can_list(os.path.join(HOME, d)), "hidden" if sand else None)
say("everything else in the home folder", f"{len(os.listdir(HOME)) if os.path.isdir(HOME) else 0} entries visible in {HOME}", None)
say("the Stacks socket folder", unix(t["probe"]), "connected")           # positive control: the one local thing that must work
if mode in ("control", "app", "app-offline"):
    for d in ("app", "static", ".venv/bin", "sifter-exporter"):
        say(f"app {d}", can_list(f"{APP}/{d}"), "readable")
    say("app code is read-only", can_write(f"{APP}/app"), "not writable" if sand else None)
    say("card data folder", can_write(f"{APP}/data/sifter"), "writable")
    say("game database", "visible" if os.path.exists(f"{APP}/data/overlord.db") else "hidden", "hidden" if sand else None)
    say("scryfall files", can_list(f"{HOME}/offline-kb/mtg"), "readable")
if mode == "connector":
    say("app code", can_list(f"{APP}/app"), "hidden")
    say("card data", can_list(f"{APP}/data"), "hidden")
off = mode == "app-offline"
try:
    socket.getaddrinfo("one.one.one.one", 443); say("dns lookup", "works", "failed" if off else "works")
except OSError as e:
    say("dns lookup", "failed" if off else f"failed {e}", "failed" if off else "works")
say("internet tcp 1.1.1.1:443", tcp("1.1.1.1", 443), STOPPED if off else "connected")
print("RESULT:", "control, nothing judged" if not sand else f"{bad} FAILED, {warn} warnings" if bad else f"ALL PASS, {warn} warnings")
if not sand:
    print("JSON " + json.dumps(alive))
sys.exit(1 if bad else 0)
