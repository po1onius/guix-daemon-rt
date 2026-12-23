import json
import os
from pathlib import Path
import select
import socket
import threading
import subprocess
import sys
import unittest

from test_support import static_program
from tests import DAEMON, Client, DaemonBase, ProtocolError, digest, nar, store_path, strings, word

HAS_TUN = Path("/dev/net/tun").exists()


class LinuxTests(DaemonBase):
    def tools(self, *flags):
        group = os.getenv("RATTLE_TEST_GROUP")
        options = ["--build-users-group=" + group] if group else []
        self.start(*options, *flags)
        c = self.client()
        self.addCleanup(self.log, c)
        self.sh = c.upload("bash", nar(Path(os.environ["RATTLE_TEST_BASH"]).read_bytes(), True))
        self.bb = c.upload("busybox", nar(Path(os.environ["RATTLE_TEST_BUSYBOX"]).read_bytes(), True))
        self.helpers = f'bb() {{ ( exec -a busybox {self.bb} "$@" ); }}\n'
        return c

    def log(self, c):
        if c.logs:
            print("构建器输出", c.logs.decode(errors="replace"), flush=True)

    def test_builtin_identity(self):
        group = os.getenv("RATTLE_TEST_GROUP")
        options = ["--build-users-group=" + group] if group else []
        if group:
            self.top.chmod(0o711)
        seen = []
        data = b"fixed output"

        def serve(handler):
            seen.append(out.stat().st_uid)
            handler.send_response(200)
            handler.send_header("Content-Length", str(len(data)))
            handler.end_headers()
            handler.wfile.write(data)

        base = self.http({"/file": serve})
        self.env["GUIX"] = str(self.top / "no-guix")
        self.start(*options)
        c = self.client()
        drv, out = self.builtin(c, "builtin-identity", base + "/file", data)
        if os.getuid() == 0 and not group:
            with self.assertRaises(ProtocolError):
                c.call(9, strings([drv]) + word(0))
            self.assertEqual(seen, [])
            self.assertFalse(out.exists())
            return
        c.call(9, strings([drv]) + word(0))
        c.assert_word(1)
        self.assertEqual(len(seen), 1)
        if group:
            import grp
            import pwd
            self.assertIn(pwd.getpwuid(seen[0]).pw_name, grp.getgrnam(group).gr_mem)
        else:
            self.assertEqual(seen[0], os.getuid())
        self.assertNotEqual(seen[0], 0)
        self.assertEqual(out.stat().st_uid, os.getuid())
        self.assertEqual(out.read_bytes(), data)

    def test_sandbox(self):
        c = self.tools()
        source = c.add("immutable", b"abcd")
        script = self.helpers + f'''set -e
test "$(bb hostname)" = localhost
test "$(bb cat {source})" = abcd
if (echo overwrite > {source}) 2>/dev/null; then exit 1; fi
test ! -e /etc/shadow
test ! -e {self.socket}
for field in CapInh CapPrm CapEff CapAmb; do
    bb grep -Eq "^$field:[[:space:]]+0+$" /proc/self/status
done
bb grep -Eq '^NoNewPrivs:[[:space:]]+1$' /proc/self/status
echo "$UID" > "$out"
'''
        drv, output = self.recipe(c, self.sh, "sandbox", script, [self.bb, source])
        c.call(9, strings([drv]) + word(0))
        c.assert_word(1)
        uid = int(Path(output).read_text())
        if os.getenv("RATTLE_TEST_GROUP"):
            self.assertNotEqual(uid, os.getuid())
            self.assertNotEqual(uid, 0)
        else:
            self.assertEqual(uid, 30001)
        self.assertEqual(Path(output).stat().st_uid, os.getuid())
        self.assertEqual(Path(source).read_bytes(), b"abcd")

    @unittest.skipUnless(os.getenv("RATTLE_TEST_AMBIENT"), "需以具有环境能力的服务账户启动")
    def test_helper_capabilities(self):
        configured = self.top / "helper"
        report = self.top / "capabilities"
        configured.write_text(f"""#!{os.environ["RATTLE_TEST_BASH"]}
set -eu
test "$1" = offload
read -r request
while read -r field value; do
    if [[ "$field" == CapAmb: ]]; then echo "$value" > "{report}"; fi
done < /proc/self/status
echo '# decline'
""")
        configured.chmod(0o700)
        self.env["GUIX"] = str(configured)
        daemon = self.start("--max-jobs=0", offload=True)
        status = Path(f"/proc/{daemon.pid}/status").read_text()
        ambient = next(line.split()[1] for line in status.splitlines() if line.startswith("CapAmb:"))
        self.assertNotEqual(int(ambient, 16), 0)
        self.declined_offload(self.client(), os.environ["RATTLE_TEST_BASH"])
        self.assertEqual(int(report.read_text().strip(), 16), 0)

    @unittest.skipUnless(os.getenv("RATTLE_TEST_SMALL_TMP"), "需独立的小容量临时文件系统")
    def test_temporary_disk_pressure(self):
        self.env["TMPDIR"] = os.environ["RATTLE_TEST_SMALL_TMP"]
        space = os.statvfs(self.env["TMPDIR"])
        self.assertLess(space.f_bavail * space.f_frsize, 8 * 1024 * 1024)
        c = self.tools("--cache-failures")
        c.options(substitutes=False)
        drv, out = self.recipe(c, self.sh, "low-space", "exit 23")
        with self.assertRaises(ProtocolError) as error:
            c.call(9, strings([drv]) + word(0))
        self.assertEqual(error.exception.status, 1)
        self.assertIn(b"8 MiB", c.logs)
        self.assertFalse(Path(out).exists())
        c.call(24)
        self.assertEqual(c.items(), [])

    @unittest.skipUnless(os.getenv("RATTLE_TEST_KVM"), "需授权映射 kvm 辅助组")
    def test_supplementary_group(self):
        c = self.tools()
        expected = os.stat("/dev/kvm").st_gid if os.getenv("RATTLE_TEST_GROUP") else 40000
        script = self.helpers + f'''set -e
test "$(bb stat -c %g /dev/kvm)" = "{expected}"
echo aux > file
bb chown "$UID":{expected} file
bb stat -c %g file > "$out"
'''
        drv, output = self.recipe(c, self.sh, "supplementary-group", script, [self.bb])
        c.call(9, strings([drv]) + word(0))
        c.assert_word(1)
        self.assertEqual(int(Path(output).read_text()), expected)

    @unittest.skipUnless(os.getuid() == 0 and os.getenv("RATTLE_TEST_USER"), "需单独的测试用户")
    def test_keep_failed(self):
        import pwd
        user = pwd.getpwnam(os.environ["RATTLE_TEST_USER"])
        self.assertNotEqual(user.pw_uid, 0)
        self.top.chmod(0o711)
        top = self.top / "builds"
        top.mkdir(mode=0o711)
        self.env["TMPDIR"] = str(top)
        c = self.tools()
        script = self.helpers + '''set -e
echo retained > report
bb chmod 6755 report
bb ln report copy
bb ln -s report link
exit 37
'''
        drv, _ = self.recipe(c, self.sh, "retained", script, [self.bb])
        subprocess.run([sys.executable, "-B", "-S", str(Path(__file__).resolve()),
                        DAEMON, "--read-retained", self.socket, drv], check=True, timeout=30,
                       user=user.pw_uid, group=user.pw_gid, extra_groups=())
        self.assertEqual(len(list(top.glob("*/top/client"))), 1)

    def fixed(self, c, name, script):
        sha = digest(b"hello\n")
        key = digest(f"fixed:out:sha256:{sha}:".encode())
        out = store_path(self.store, "output:out", key, name)
        paths = [self.sh, self.bb]
        sources = json.dumps(sorted(paths), separators=(",", ":"))
        encoded = (f'Derive([("out","{out}","sha256","{sha}")],[],{sources},"x86_64-linux",'
                   f'"{self.sh}",["-c",{json.dumps(self.helpers + script)}],[("out","{out}")])').encode()
        drv = c.add(name + ".drv", encoded, paths)
        c.call(9, strings([drv]) + word(0))
        c.assert_word(1)
        self.assertEqual(Path(out).read_bytes(), b"hello\n")

    def network(self, private):
        c = self.tools(*(["--isolate-host-loopback"] if private else []))
        targets = [("literal", "127.0.0.1"), ("local", "localhost"), ("gateway", "10.0.2.2")]
        if os.getenv("RATTLE_TEST_HOST_ALIAS"):
            targets.append(("alias", os.environ["RATTLE_TEST_HOST_ALIAS"]))
        if os.getenv("RATTLE_TEST_IPV6"):
            targets.append(("v6", "fd00::2"))
        for name, host in targets:
            with socket.socket(socket.AF_INET6 if name == "v6" else socket.AF_INET) as server:
                server.bind(("::1" if name == "v6" else "127.0.0.1", 0))
                port = server.getsockname()[1]
                server.listen()
                server.settimeout(25)
                command = f"bb nc -w 5 {host} {port}"
                if private or not HAS_TUN:
                    interface = 'bb grep -q "tap0:" /proc/net/dev' if HAS_TUN else (
                        'bb grep -q "lo:" /proc/net/dev && ! bb grep -q "tap0:" /proc/net/dev')
                    script = f'''{interface} || exit 4
if {command}; then exit 3; else echo hello > "$out"; fi'''
                    self.fixed(c, ("private-" if private else "offline-") + name, script)
                    self.assertFalse(select.select([server], [], [], 0)[0])
                else:
                    def respond():
                        peer, _ = server.accept()
                        with peer:
                            peer.sendall(b"hello\n")
                    worker = threading.Thread(target=respond, daemon=True)
                    worker.start()
                    self.fixed(c, "net-" + name, command + ' > "$out"')
                    worker.join(timeout=5)
                    self.assertFalse(worker.is_alive())

    @unittest.skipUnless(HAS_TUN, "宿主回环转发需要 /dev/net/tun")
    def test_host_loopback(self):
        self.network(False)

    @unittest.skipUnless(HAS_TUN, "验证 slirp 回环隔离需要 /dev/net/tun")
    def test_isolated_loopback(self):
        self.network(True)

    @unittest.skipIf(HAS_TUN, "仅在缺少 /dev/net/tun 时验证断网回退")
    def test_missing_tun(self):
        self.network(False)


def read_retained(address, drv):
    check = unittest.TestCase()
    client = Client(address)
    try:
        client.options(substitutes=False, keep_failed=True)
        with check.assertRaisesRegex(ProtocolError, "exit code 37"):
            client.call(9, strings([drv]) + word(0))
        marker = "保留失败构建目录 "
        path = Path(client.logs.decode().split(marker)[1].splitlines()[0])
        for name in ("report", "copy", "link"):
            entry = path / name
            check.assertEqual(entry.lstat().st_uid, os.getuid())
            check.assertEqual(entry.stat().st_mode & 0o6000, 0)
            check.assertEqual(entry.read_text(), "retained\n")
        (path / "client").write_text("ok")
    finally:
        client.close()


if __name__ == "__main__":
    if sys.argv[1:2] == ["--read-retained"]:
        read_retained(*sys.argv[2:])
    else:
        os.environ["RATTLE_TEST_BASH"] = static_program("RATTLE_TEST_BASH", "bash-static", "bash")
        os.environ["RATTLE_TEST_BUSYBOX"] = static_program("RATTLE_TEST_BUSYBOX", "busybox-static", "busybox")
        unittest.main(verbosity=2)
