import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import tempfile

from test_support import setup_signing, static_program


def tool(name):
    binary = shutil.which(name)
    if not binary:
        raise SystemExit(f"测试环境缺少 {name}")
    return str(Path(binary).resolve())


def run(daemon, top):
    env = dict(os.environ, GUIX=tool("guix"), SUBJECT=str(daemon), LAB=str(top),
               SSHD=tool("sshd"), HOME=str(top / "home"), USER="runner", LOGNAME="runner",
               NIX_STORE_DIR=str(top / "store"))
    for key in ("SSH_AUTH_SOCK", "SSH_AGENT_PID", "LISTEN_PID", "LISTEN_FDS", "LISTEN_FDNAMES"):
        env.pop(key, None)
    env["RATTLE_TEST_BASH"] = static_program("RATTLE_TEST_BASH", "bash-static", "bash")
    bash = tool("bash")
    keygen = tool("ssh-keygen")
    for directory in ("home", "store", "host-data"):
        (top / directory).mkdir(mode=0o700)
    for side in ("local", "remote"):
        for name in ("log", "db", "state", "config", "cache"):
            (top / side / name).mkdir(parents=True)
        values = dict(GUIX_STATE_DIRECTORY=top / side / "state",
                      GUIX_CONFIGURATION_DIRECTORY=top / side / "config",
                      GUIX_DATABASE_DIRECTORY=top / side / "db",
                      GUIX_LOG_DIRECTORY=top / side / "log",
                      GUIX_DAEMON_SOCKET=top / side / "socket",
                      XDG_CACHE_HOME=top / side / "cache",
                      GUIX=env["GUIX"], NIX_STORE_DIR=env["NIX_STORE_DIR"])
        (top / side / "environment").write_text("".join(
            f"export {name}={shlex.quote(str(value))}\n" for name, value in values.items()))
    setup_signing(env["GUIX"], top / "local/config", top / "remote/config")
    for key in ("host", "guest"):
        subprocess.run([keygen, "-q", "-N", "", "-t", "ed25519", "-f", top / key], check=True)
    host = " ".join((top / "host.pub").read_text().split()[:2])
    (top / "guest.pub").rename(top / "home" / "authorized_keys")
    (top / "passwd").write_text(f"root:x:0:0::/root:{bash}\nrunner:x:1000:1000::{top}/home:{bash}\n")
    repl = top / "remote/repl"
    repl.write_text(f"""#!{bash}
source {top}/remote/environment
exec "$GUIX" repl -t machine
""")
    repl.chmod(0o700)
    (top / "sshd.conf").write_text(f"""Port 22345
ListenAddress 127.0.0.1
PidFile {top}/sshd.pid
HostKey {top}/host
AuthorizedKeysFile {top}/home/authorized_keys
AuthenticationMethods publickey
PasswordAuthentication no
KbdInteractiveAuthentication no
AllowUsers runner
DisableForwarding yes
PermitTTY no
ForceCommand {repl}
""")
    (top / "local/config/machines.scm").write_text(f"""(list (build-machine
        (name "127.0.0.1") (user "runner") (port 22345)
        (private-key "{top}/guest") (host-key "{host}")
        (systems '("x86_64-linux"))
        (daemon-socket "{top}/remote/socket")
        (overload-threshold #f)))
""")
    (top / "client.scm").write_text('''(use-modules (guix) (ice-9 textual-ports))
(with-store store
  (set-build-options store #:use-substitutes? #f #:max-build-jobs 0
                     #:print-build-trace #t #:timeout 60)
  (let* ((bash (add-to-store store "bash" #t "sha256" (getenv "RATTLE_TEST_BASH")))
         (drv (derivation store "remote" bash
                          '("-c" "echo remote-works > $out")
                          #:sources (list bash))))
    (build-derivations store (list drv))
    (unless (string=? "remote-works\\n"
                      (call-with-input-file (derivation->output-path drv)
                        get-string-all))
      (error "远程构建结果不符"))))
''')
    (top / "remote.sh").write_text('''set -eu
source "$LAB/remote/environment"
"$SUBJECT" --no-offload --no-substitutes --allow-aslr --listen "$GUIX_DAEMON_SOCKET" --debug >"$LAB/remote/server.log" 2>&1 &
remote=$!
"$SSHD" -D -e -f "$LAB/sshd.conf" >"$LAB/sshd.log" 2>&1 &
server=$!
trap 'kill "$remote" "$server" || :' EXIT
for i in $(seq 200); do
    if test -s "$LAB/sshd.pid" && test -S "$GUIX_DAEMON_SOCKET"; then break; fi
    sleep .02
done
kill -0 "$remote" "$server"
unshare --user --map-root-user --mount bash -ec '
    mount --make-rprivate /
    mount --bind "$LAB/host-data" "$LAB/store"
    exec unshare --user --map-user=1000 --map-group=1000 bash "$LAB/local.sh"
'
''')
    (top / "local.sh").write_text('''set -eu
source "$LAB/local/environment"
"$SUBJECT" --no-substitutes --allow-aslr --max-jobs=0 --listen "$GUIX_DAEMON_SOCKET" --debug >"$LAB/local/server.log" 2>&1 &
server=$!
trap 'kill "$server" || :' EXIT
for i in $(seq 200); do
    if test -S "$GUIX_DAEMON_SOCKET"; then break; fi
    sleep .02
done
timeout 90 "$GUIX" repl "$LAB/client.scm"
''')
    try:
        subprocess.run(["unshare", "--user", "--map-root-user", "--net", "--mount",
                        "--pid", "--fork", "--kill-child", "--mount-proc", bash, "-ec", '''
ip link set lo up
mount --make-rprivate /
mount --bind "$LAB/passwd" /etc/passwd
if test -d /var/run/nscd; then mount -t tmpfs -o mode=0755 none /var/run/nscd; fi
exec unshare --user --map-user=1000 --map-group=1000 bash "$LAB/remote.sh"
'''], env=env, timeout=120, check=True)
    except subprocess.SubprocessError:
        for name in ("sshd.log", "local/server.log", "remote/server.log"):
            if (top / name).exists():
                print((top / name).read_text()[-2048:], file=sys.stderr)
        raise
    first, = (top / "store").glob("*-remote")
    second = top / "host-data" / first.name
    if first.samefile(second) or first.read_bytes() != second.read_bytes():
        raise RuntimeError("远端和本地存储未正确隔离或内容不一致")
    print("SSH 卸载、签名归档传输和本地登记通过")


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(dir="/tmp", prefix="guix-offload-") as directory:
        run(Path(sys.argv[1]).resolve(), Path(directory))
