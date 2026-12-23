import bz2
import contextlib
import gzip
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import lzma
import os
from pathlib import Path
import shutil
import socket
import sqlite3
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest

DAEMON = Path(sys.argv.pop(1)).resolve()
ALPHABET = "0123456789abcdfghijklmnpqrsvwxyz"
LAST = 0x616C7473
ERROR = 0x63787470
NEXT = 0x6F6C6D67
READ = 0x64617461
WRITE = 0x64617416


def word(value):
    return struct.pack("<Q", value)


def blob(value):
    if isinstance(value, str):
        value = value.encode()
    return word(len(value)) + value + bytes(-len(value) % 8)


def strings(values):
    return word(len(values)) + b"".join(map(blob, values))


def nar(contents, executable=False):
    return (b"".join(map(blob, ["nix-archive-1", "(", "type", "regular"]))
            + (blob("executable") + blob("") if executable else b"")
            + blob("contents") + blob(contents) + blob(")"))


def digest(data):
    return hashlib.sha256(data).hexdigest()


def base32(data):
    bits = int.from_bytes(data, "little")
    top = (len(data) * 8 - 1) // 5 * 5
    return "".join(ALPHABET[(bits >> shift) & 31] for shift in range(top, -1, -5))


def store_path(store, kind, sha, name):
    data = f"{kind}:sha256:{sha}:{store}:{name}".encode()
    folded = bytearray(20)
    for i, byte in enumerate(hashlib.sha256(data).digest()):
        folded[i % 20] ^= byte
    return f"{store}/{base32(folded)}-{name}"


class ProtocolError(Exception):
    def __init__(self, message, status):
        super().__init__(message)
        self.status = status


class Client:
    def __init__(self, address, minor=100):
        self.minor = minor
        self.sock = socket.socket(socket.AF_INET if isinstance(address, tuple) else socket.AF_UNIX)
        self.sock.settimeout(30)
        self.sock.connect(address)
        self.file = self.sock.makefile("rb")
        self.logs = bytearray()
        self.sock.sendall(word(0x6E697863))
        self.assert_word(0x6478696F)
        self.assert_word(0x164)
        self.sock.sendall(word(256 + minor) + (word(0) if minor >= 14 else b"")
                          + (word(1) if minor >= 11 else b""))
        self.finish()

    def close(self):
        self.file.close()
        self.sock.close()

    def number(self):
        return struct.unpack("<Q", self.file.read(8))[0]

    def assert_word(self, expected):
        actual = self.number()
        if expected != actual:
            raise AssertionError((expected, actual))

    def bytes(self):
        length = self.number()
        data = self.file.read(length)
        if len(data) != length or self.file.read(-length % 8) != bytes(-length % 8):
            raise AssertionError("服务端字符串帧截断或填充错误")
        return data

    def text(self):
        return self.bytes().decode()

    def items(self):
        return [self.text() for _ in range(self.number())]

    def finish(self, source=b""):
        result = bytearray()
        while True:
            tag = self.number()
            if tag == LAST:
                return bytes(result)
            if tag == ERROR:
                raise ProtocolError(self.text(), self.number() if self.minor >= 8 else None)
            if tag == NEXT:
                self.logs.extend(self.bytes())
            elif tag == WRITE:
                result.extend(self.bytes())
            elif tag == READ:
                count = min(self.number(), 16381)
                self.sock.sendall(blob(source[:count]))
                source = source[count:]
            else:
                raise AssertionError(f"未知协议标记 {tag:#x}")

    def call(self, op, args=b"", source=b""):
        self.sock.sendall(word(op) + args)
        return self.finish(source)

    def options(self, pairs=(), substitutes=True, offload=False, keep_failed=False, keep_going=False):
        prefix = [keep_failed, keep_going, 0, 1]
        if self.minor < 97:
            prefix += [2, 60]
        if self.minor >= 2:
            prefix += [int(offload)]
        if self.minor >= 4:
            prefix += [0, 0, 1]
        if 6 <= self.minor < 97:
            prefix += [2]
        if self.minor >= 10:
            prefix += [int(substitutes)]
        fields = b"".join(map(word, prefix))
        if self.minor >= 12:
            fields += word(len(pairs)) + b"".join(blob(k) + blob(v) for k, v in pairs)
        self.call(19, fields)

    def add(self, name, data, refs=()):
        self.call(8, blob(name) + blob(data) + strings(refs))
        return self.text()

    def upload(self, name, archive, recursive=True, algorithm="sha256"):
        self.call(7, blob(name) + word(1) + word(recursive) + blob(algorithm) + archive)
        return self.text()

    def gc(self, action, paths=(), ignore=False, limit=2**64 - 1):
        return self.collect(action, paths, ignore, limit)[0]

    def collect(self, action, paths=(), ignore=False, limit=2**64 - 1):
        self.call(20, word(action) + strings(paths) + word(ignore) + word(limit) + word(0) * 3)
        result = self.items()
        freed = self.number()
        self.assert_word(0)
        return result, freed


class DaemonBase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.top = Path(tmp.name).resolve()
        self.socket = str(self.top / "socket")
        self.store = self.top / "store"
        self.env = dict(os.environ, GUIX=os.getenv("GUIX") or shutil.which("guix"),
                        GUIX_STATE_DIRECTORY=str(self.top / "state"),
                        GUIX_LOG_DIRECTORY=str(self.top / "logs"), GUIX_DATABASE_DIRECTORY=str(self.top / "db"),
                        NIX_STORE_DIR=str(self.store), GUIX_CONFIGURATION_DIRECTORY=str(self.top / "etc"),
                        GUIX_DAEMON_SOCKET=self.socket, XDG_CACHE_HOME=str(self.top / "cache"))
        for name in ("LISTEN_PID", "LISTEN_FDS", "LISTEN_FDNAMES"):
            self.env.pop(name, None)

    def start(self, *options, executable=DAEMON, offload=False, substitutes=False, stderr=None):
        local = [] if offload else ["--no-offload"]
        cache = [] if substitutes else ["--no-substitutes"]
        process = subprocess.Popen([executable, "--listen", self.socket, *cache, *local,
                                    "--allow-aslr", *options], env=self.env, stderr=stderr)
        self.addCleanup(self.stop, process)
        for _ in range(300):
            if process.poll() is not None:
                self.fail(f"服务启动失败 {process.returncode}")
            if Path(self.socket).is_socket():
                return process
            time.sleep(0.01)
        self.fail("等待服务超时")

    def stop(self, process):
        if process.poll() is None:
            process.terminate()
            process.wait(5)

    def client(self, address=None, minor=100):
        client = Client(address or self.socket, minor)
        self.addCleanup(client.close)
        return client

    def declined_offload(self, client, bash):
        client.options(substitutes=False, offload=True)
        builder = client.upload("bash", nar(Path(bash).read_bytes(), True))
        drv, _ = self.recipe(client, builder, "offload-probe", "exit 1")
        with self.assertRaisesRegex(ProtocolError, "no build machines available"):
            client.call(9, strings([drv]) + word(0))

    def forbid_guix(self):
        command = self.top / "unexpected-guix"
        report = self.top / "unexpected-commands"
        command.write_text(f"""#!{shutil.which("bash")}
echo "$1" >> "{report}"
exit 90
""")
        command.chmod(0o700)
        self.env["GUIX"] = str(command)
        self.addCleanup(lambda: self.assertFalse(report.exists(), report.read_text() if report.exists() else ""))

    def http(self, resources):
        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                resource = resources.get(self.path)
                if resource is None:
                    self.send_error(404)
                elif callable(resource):
                    resource(self)
                else:
                    self.send_response(200)
                    self.send_header("Content-Length", str(len(resource)))
                    self.end_headers()
                    self.wfile.write(resource)

        for key in list(self.env):
            if key.lower().endswith("_proxy"):
                self.env.pop(key)
        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, args=(0.05,), daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(thread.join, 2)
        self.addCleanup(server.shutdown)
        return f"http://127.0.0.1:{server.server_port}"

    def recipe(self, c, builder, name, script, sources=(), dependencies=()):
        def encode(path, mask):
            output = json.dumps(path)
            shell = json.dumps(builder)
            inputs = json.dumps(sorted([builder, *sources]), separators=(",", ":"))
            keys = sorted(key if mask else drv for drv, key in dependencies)
            drvs = ",".join(f'({json.dumps(key)},["out"])' for key in keys)
            return (f'Derive([("out",{output},"","")],[{drvs}],{inputs},"x86_64-linux",'
                    f'{shell},["-c",{json.dumps(script)}],[("out",{output})])').encode()
        output = store_path(self.store, "output:out", digest(encode("", True)), name)
        refs = [builder, *sources, *(dep for dep, _ in dependencies)]
        drv = c.add(name + ".drv", encode(output, False), refs)
        c.call(22, blob(drv))
        self.assertEqual(c.items(), [output])
        c.call(28, blob(drv))
        self.assertEqual(c.items(), ["out"])
        return drv, output

    def builtin(self, c, name, url, data, *, commit=None, recursive=False, executable=False,
                methods="(upstream)", **mirrors):
        if commit is not None or executable:
            sha = digest(data if commit is not None else nar(data, True))
            algorithm = "r:sha256"
            out = store_path(self.store, "source", sha, name)
        else:
            sha = digest(data)
            algorithm = "sha256"
            key = digest(f"fixed:out:sha256:{sha}:".encode())
            out = store_path(self.store, "output:out", key, name)
        encoded = "(" + " ".join(map(json.dumps, url)) + ")" if isinstance(url, list) else json.dumps(url)
        env = {"out": out, "url": encoded, **mirrors}
        if methods is not None:
            env["download-methods"] = methods
        if executable:
            env["executable"] = "1"
        if commit is not None:
            env.update({"commit": commit, "recursive?": "#t" if recursive else "#f"})
        args = ",".join(f"({json.dumps(k)},{json.dumps(v)})" for k, v in sorted(env.items()))
        source = sorted(set(mirrors.values()))
        inputs = json.dumps(source, separators=(",", ":"))
        builder = "builtin:git-download" if commit is not None else "builtin:download"
        body = (f'Derive([("out","{out}","{algorithm}","{sha}")],[],{inputs},'
                f'"x86_64-linux","{builder}",[],[{args}])')
        drv = c.add(name + ".drv", body, source)
        return drv, Path(out)


class DaemonTests(DaemonBase):
    def test_builtin_download(self):
        data = b"hello\n" * 16385
        resources = {"/plain": data, "/upstream/source": data, "/by-hash/" + digest(data): data}
        base = self.http(resources)
        self.forbid_guix()
        self.start()
        c = self.client()
        c.options(substitutes=False)
        mirrors = c.add("mirrors", f'((example "{base}/upstream/"))')
        content = c.add("content-addressed-mirrors", f"""
(begin
 (use-modules (guix base16) (guix base32))
 (list (lambda (file algo hash)
         (string-append "{base}/by-hash/" (bytevector->base16-string hash)))))
""")
        for name, url, options in (
                ("direct", base + "/plain", {"methods": None}),
                ("executable", base + "/plain", {"executable": True}),
                ("multiple", [base + "/missing", base + "/plain"], {}),
                ("mirror", "mirror://example/source", {"mirrors": mirrors}),
                ("content", base + "/missing", {"content-addressed-mirrors": content,
                                                "methods": "(upstream content-addressed-mirrors)"})):
            with self.subTest(name=name):
                drv, out = self.builtin(c, name, url, data, **options)
                for mode in (0, 2):
                    c.call(9, strings([drv]) + word(mode))
                    c.assert_word(1)
                    self.assertEqual(out.read_bytes(), data)
                self.assertEqual(out.stat().st_mode & 0o777, 0o555 if name == "executable" else 0o444)
        self.assertIn(b"@ download-started", c.logs)
        self.assertIn(b"@ download-succeeded", c.logs)

    def test_builtin_download_rejection(self):
        value = b"private"
        source = self.top / "test-source"
        source.write_bytes(value)

        def redirect(handler):
            handler.send_response(302)
            handler.send_header("Location", source.as_uri())
            handler.end_headers()

        requests = []

        def forbidden(handler):
            requests.append(handler.path)
            handler.send_response(200)
            handler.send_header("Content-Length", str(len(value)))
            handler.end_headers()
            handler.wfile.write(value)

        base = self.http({"/redirect": redirect, "/wrong": b"other", "/valid": forbidden})
        self.forbid_guix()
        self.start()
        c = self.client()
        for name, url, options in (
                ("local", source.as_uri(), {}),
                ("redirect", base + "/redirect", {}),
                ("list", [base + "/valid", source.as_uri()], {}),
                ("wrong", base + "/wrong", {}),
                ("git", source.as_uri(), {"commit": "main"}),
                ("disabled", base + "/valid", {"methods": "()"})):
            with self.subTest(name=name):
                drv, out = self.builtin(c, name, url, value, **options)
                with self.assertRaises(ProtocolError):
                    c.call(9, strings([drv]) + word(0))
                self.assertFalse(out.exists())
                c.call(1, blob(str(out)))
                c.assert_word(0)
                self.assertEqual(requests, [])

    def test_builtin_download_retry(self):
        data = os.urandom(131073)
        attempts = []

        def interrupted(handler):
            attempts.append(handler.path)
            handler.send_response(200)
            handler.send_header("Content-Length", str(len(data)))
            handler.end_headers()
            handler.wfile.write(data[:65536] if len(attempts) == 1 else data)

        base = self.http({"/source": interrupted})
        self.forbid_guix()
        self.start()
        c = self.client()
        c.options(substitutes=False)
        drv, out = self.builtin(c, "retry", base + "/source", data)
        with self.assertRaises(ProtocolError):
            c.call(9, strings([drv]) + word(0))
        self.assertFalse(out.exists())
        self.assertFalse(Path(str(out) + ".lock").exists())
        c.call(1, blob(str(out)))
        c.assert_word(0)
        c.call(9, strings([drv]) + word(0))
        c.assert_word(1)
        self.assertEqual(out.read_bytes(), data)
        self.assertEqual(attempts, ["/source", "/source"])

    def test_command_line(self):
        for arguments, prefix in ((["--help"], b"Usage: guix-daemon"),
                                  (["-M2", "-c", "1", "--version"], b"guix-daemon (GNU Guix)")):
            output = subprocess.check_output([DAEMON, *arguments], env=self.env, timeout=5)
            self.assertTrue(output.startswith(prefix), output)
        missing = subprocess.run([DAEMON, "--listen"], env=self.env, timeout=5, capture_output=True)
        self.assertEqual(missing.returncode, 1)
        self.assertIn("--listen 缺少参数".encode(), missing.stderr)
        self.assertFalse(Path(self.socket).exists())

    def test_broken_output_streams(self):
        reader, writer = os.pipe()
        os.close(reader)
        with os.fdopen(writer, "wb") as broken:
            result = subprocess.run([DAEMON, "--help"], env=self.env, timeout=5, stdout=broken, stderr=broken)
            self.assertEqual(result.returncode, 1)
            self.start("--debug", stderr=broken)
            c = self.client()
            self.assertEqual(Path(c.add("no-log", b"ok")).read_bytes(), b"ok")

    def test_truncated_frame_closes_session(self):
        self.start()
        c = self.client()
        c.options([("build-extra-chroot-dirs", "a" * 131073)])
        c.sock.sendall(word(1) + word(65537) + b"x" * 65536)
        c.sock.shutdown(socket.SHUT_WR)
        with self.assertRaisesRegex(ProtocolError, "unexpected end-of-file"):
            c.finish()
        self.assertEqual(c.file.read(1), b"")
        other = self.client()
        self.assertEqual(Path(other.add("healthy", b"data")).read_bytes(), b"data")

    def test_archive_authentication(self):
        from test_support import setup_signing
        config = Path(self.env["GUIX_CONFIGURATION_DIRECTORY"])
        config.mkdir()
        setup_signing(shutil.which("guix"), config)
        self.forbid_guix()
        self.start("--disable-chroot")
        c = self.client()
        shell = c.upload("bash", nar(Path(shutil.which("bash")).read_bytes(), True))
        drv, path = self.recipe(c, shell, "sign", 'printf signed > "$out"')
        c.call(9, strings([drv]) + word(0))
        c.assert_word(1)
        key = config / "signing-key.sec"
        key.chmod(0o644)
        with self.assertRaisesRegex(ProtocolError, "should be secret"):
            c.call(16, blob(path) + word(1))
        key.chmod(0o400)
        real = key.rename(config / "secret")
        key.symlink_to(real)
        with self.assertRaises(ProtocolError):
            c.call(16, blob(path) + word(1))
        key.unlink()
        real.rename(key)
        other = self.top / "other"
        other.mkdir()
        setup_signing(shutil.which("guix"), other)
        public = config / "signing-key.pub"
        original = public.rename(config / "public")
        (other / public.name).rename(public)
        with self.assertRaisesRegex(ProtocolError, "密钥对"):
            c.call(16, blob(path) + word(1))
        original.replace(public)
        data = c.call(16, blob(path) + word(1))
        c.assert_word(1)
        self.assertEqual(c.gc(3, [path]), [path])
        prefix = nar(b"signed") + word(0x4558494E) + blob(path) + strings([]) + blob(drv) + word(1)
        self.assertTrue(data.startswith(prefix))
        self.assertIn(b"(signature", data[len(prefix):])

        def reject(stream, reason):
            with self.assertRaisesRegex(ProtocolError, reason):
                c.call(27, source=word(1) + stream + word(0))
            self.assertFalse(Path(path).exists())
            self.assertFalse(list(self.store.glob("tmp-*")))

        reject(data.replace(b"signed", b"broken", 1), "signed hash")
        corrupted = bytearray(data)
        offset = data.index(b"#", data.index(b"(sig-val", len(prefix))) + 1
        corrupted[offset] = ord("0") if data[offset] != ord("0") else ord("1")
        reject(bytes(corrupted), "invalid signature")
        reject(prefix + blob(b"(signature)"), "corrupt signature")
        reject(prefix + word(16_777_217), "too long")
        acl = config / "acl"
        authorized = acl.read_bytes()
        acl.write_bytes(b"(acl)")
        reject(data, "unauthorized")
        acl.write_bytes(authorized.replace(b"import", b"other"))
        reject(data, "授权列表")
        acl.write_bytes(authorized)
        c.call(27, source=word(1) + data + word(0))
        self.assertEqual(c.items(), [path])
        self.assertEqual(Path(path).read_bytes(), b"signed")

    def test_versions_and_recovery(self):
        self.start()
        for minor in (1, 5, 8, 12, 14, 15, 96, 97, 100):
            c = self.client(minor=minor)
            c.options()
            with self.assertRaises(ProtocolError) as failure:
                c.call(1, blob("invalid"))
            self.assertEqual(failure.exception.status, 1 if minor >= 8 else None)
            c.call(80)
            self.assertEqual(c.items(), ["download", "git-download"])
            c.call(81)
            self.assertEqual(c.items(), [])
            c.close()

    def test_database_and_closure(self):
        self.start()
        c = self.client()
        data = bytes(range(256))
        a = c.add("binary", data)
        self.assertEqual(a, store_path(self.store, "text", digest(data), "binary"))
        b = c.add("another", b"foo", [a, a])
        self.assertEqual(b, store_path(self.store, "text:" + a, digest(b"foo"), "another"))
        for op, arg, expected in [(5, blob(b), [a]), (6, blob(a), [b]), (23, b"", sorted([a, b])),
                                  (31, strings([a, a, b]), sorted([a, b])), (33, blob(a), [])]:
            c.call(op, arg)
            self.assertEqual(c.items(), expected)
        c.call(4, blob(a))
        self.assertEqual(c.text(), digest(nar(data)))
        c.call(26, blob(b))
        self.assertEqual((c.text(), c.text(), c.items()), ("", digest(nar(b"foo")), [a]))
        self.assertGreater(c.number(), 0)
        c.assert_word(len(nar(b"foo")))
        c.call(29, blob(Path(b).name[:32]))
        self.assertEqual(c.text(), b)
        c.call(18, blob(a))
        self.assertEqual(c.text(), "")
        with self.assertRaises(ProtocolError):
            c.add("bad-ref", b"xyz", [store_path(self.store, "text", digest(b"missing"), "absent")])
        with contextlib.closing(sqlite3.connect(self.top / "db/db.sqlite")) as db:
            self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])
            self.assertEqual(db.execute("SELECT count(*) FROM ValidPaths").fetchone(), (2,))
        self.assertEqual((self.top / "db/schema").read_text(), "7")

    def test_nar_and_import(self):
        self.start()
        c = self.client()
        data = bytes(range(256)) * 1301 + b"x"
        archive = nar(data, True)
        path = c.upload("large", archive)
        self.assertEqual(path, store_path(self.store, "source", digest(archive), "large"))
        self.assertEqual(Path(path).stat().st_mode & 0o777, 0o555)
        self.assertEqual(Path(path).stat().st_mtime, 1)
        dump = c.call(16, blob(path) + word(0))
        c.assert_word(1)
        self.assertEqual(dump, archive + word(0x4558494E) + blob(path) + strings([]) + blob("") + word(0))
        self.assertEqual(c.gc(3, [path]), [path])
        with self.assertRaises(ProtocolError):
            c.call(27, source=word(1) + dump.replace(data, b"y" + data[1:]) + word(0))
        self.assertFalse(Path(path).exists())
        c.call(27, source=word(1) + dump + word(0))
        self.assertEqual(c.items(), [path])
        self.assertEqual(Path(path).read_bytes(), data)
        flat = c.upload("flat", archive, False)
        self.assertEqual(Path(flat).stat().st_mode & 0o777, 0o444)
        self.assertEqual(Path(flat).read_bytes(), data)
        c.call(35, word(1) + word(0))
        c.assert_word(0)

    def test_archive_hashes(self):
        self.start()
        c = self.client()
        data = bytes(range(256)) * 513 + b"end"
        source = nar(data, True)
        for algorithm, hasher in (("md5", hashlib.md5), ("sha1", hashlib.sha1),
                                  ("sha256", hashlib.sha256), ("sha512", hashlib.sha512),
                                  ("sha3-256", hashlib.sha3_256), ("sha3-512", hashlib.sha3_512),
                                  ("blake2s-256", hashlib.blake2s)):
            for recursive in (False, True):
                with self.subTest(algorithm=algorithm, recursive=recursive):
                    item = c.upload("item", source, recursive, algorithm)
                    expected = hasher(source if recursive else data).hexdigest()
                    if recursive and algorithm == "sha256":
                        path = store_path(self.store, "source", expected, "item")
                    else:
                        prefix = "r:" if recursive else ""
                        key = digest(f"fixed:out:{prefix}{algorithm}:{expected}:".encode())
                        path = store_path(self.store, "output:out", key, "item")
                    self.assertEqual(item, path)
                    self.assertEqual(Path(item).read_bytes(), data)
                    c.call(4, blob(path))
                    self.assertEqual(c.text(), digest(nar(data, recursive)))

    def test_text_stream(self):
        self.start()
        c = self.client()
        anchor = c.add("anchor", b"a")
        for size in (0, 7, 65535, 65536, 65537, 1024 * 1024 + 3):
            data = (bytes(range(256)) * (size // 256 + 1))[:size]
            path = c.add("text", data, [anchor])
            self.assertEqual(path, store_path(self.store, "text:" + anchor, digest(data), "text"))
            self.assertEqual(Path(path).read_bytes(), data)
            c.call(4, blob(path))
            self.assertEqual(c.text(), digest(nar(data)))
        self.assertFalse(list(self.store.glob("tmp-*")))

    def test_upload_recovery(self):
        self.start()
        c = self.client()
        directory = b"".join(map(blob, ["nix-archive-1", "(", "type", "directory", ")"]))
        with self.assertRaisesRegex(ProtocolError, "regular file expected"):
            c.upload("flat", directory, False)
        with self.assertRaisesRegex(ProtocolError, "can't begin with dot"):
            c.upload(".hidden", nar(b"invalid"))
        with self.assertRaisesRegex(ProtocolError, "empty string is not a valid name"):
            c.add("", "invalid")
        with self.assertRaisesRegex(ProtocolError, "invalid character `/' in name `bad/name'"):
            c.add("bad/name", b"x" * 65537)
        with self.assertRaisesRegex(ProtocolError, "unknown hash algorithm"):
            c.upload("unknown", nar(b"data"), algorithm="missing")
        self.assertTrue(Path(c.upload("directory", directory)).is_dir())
        self.assertFalse(list(self.store.glob("tmp-*")))

    def test_busy_store_items(self):
        self.env["NIX_STORE"] = self.env.pop("NIX_STORE_DIR")
        self.forbid_guix()
        self.start()
        c = self.client()
        held, mapped, first, second, dead = [
            c.add(name, b"contents") for name in ("held", "mapped", "first", "second?=value", "dead")]
        dependency = c.add("dependency", b"dependency")
        distant = c.add("distant", b"distant", [dependency])
        folder = c.upload("work", b"".join(map(blob, ["nix-archive-1", "(", "type", "directory", ")"])))
        bash = c.upload("bash", nar(Path(shutil.which("bash")).read_bytes(), True))
        self.assertEqual(c.gc(0), [])
        with contextlib.ExitStack() as stack:
            def start(command, **kwargs):
                process = stack.enter_context(subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, **kwargs))
                stack.callback(self.stop, process)
                self.assertEqual(process.stdout.readline(), b"ready\n")
            start([bash, "-c", "echo ready; read -r line"], cwd=folder,
                  env=dict(os.environ, GC_PATH=f"{first}/bin:{second}/lib", GC_OTHER=dead + "suffix"))
            start([sys.executable, "-B", "-c", """
import ctypes, mmap, sys
held = open(sys.argv[1], "rb")
with open(sys.argv[2], "rb") as source:
    mapping = ctypes.CDLL(None).mmap
    mapping.restype = ctypes.c_void_p
    if mapping(None, 8, mmap.PROT_READ, mmap.MAP_PRIVATE, source.fileno(), 0) == ctypes.c_void_p(-1).value:
        raise RuntimeError("无法创建测试文件映射")
print("ready", flush=True)
sys.stdin.readline()
""", held, mapped], env={**os.environb, b"GC_LONG": b"\xff" + b"x" * 65534 + os.fsencode(distant)})
            live = {held, mapped, first, second, folder, bash, distant, dependency}
            self.assertEqual(set(c.gc(0)), live)
            with self.assertRaisesRegex(ProtocolError, "still alive"):
                c.gc(3, [held])
            self.assertEqual(c.gc(2), [dead])
        self.assertEqual(c.gc(0), [])
        self.assertEqual(set(c.gc(2)), live)

    def test_temporary_roots(self):
        self.start()
        c = self.client()
        first = c.add("base", "first")
        second = c.add("ref", "second", [first])
        c.call(11, blob(second))
        c.assert_word(1)
        observer = self.client()
        self.assertIn(first, observer.gc(0))
        with self.assertRaises(ProtocolError):
            observer.gc(3, [first])
        with self.assertRaises(ProtocolError):
            observer.gc(2, ignore=True)
        link = self.top / "root"
        link.symlink_to(second)
        c.call(12, blob(str(link)))
        c.assert_word(1)
        c.call(13)
        c.assert_word(1)
        c.call(14)
        self.assertIn((str(link), second), [(c.text(), c.text()) for _ in range(c.number())])
        link.unlink()
        self.assertIn(second, c.gc(1))
        self.assertEqual(set(c.gc(3, [first])), {first, second})

    @unittest.skipIf(os.getuid() == 0, "需非特权服务账户")
    def test_readonly_profile_parent(self):
        parent = self.top / "state/profiles/per-user"
        parent.mkdir(parents=True, mode=0o555)
        self.addCleanup(parent.chmod, 0o755)
        self.start()
        c = self.client()
        self.assertEqual(Path(c.add("profile-independent", b"ok")).read_bytes(), b"ok")
        self.assertEqual(list(parent.iterdir()), [])

    def test_byte_roots(self):
        self.start()
        c = self.client()
        first = c.add("first", b"a")
        second = c.add("second", b"b")
        direct = os.fsencode(self.top / "state/gcroots") + b"/root-\xff"
        indirect = os.fsencode(self.top) + b"/link-\xfe"
        os.symlink(os.fsencode(first), direct)
        os.symlink(os.path.relpath(os.fsencode(second), os.fsencode(self.top)), indirect)
        c.call(12, blob(indirect))
        c.assert_word(1)
        c.call(14)
        roots = {(c.bytes(), c.text()) for _ in range(c.number())}
        self.assertIn((direct, first), roots)
        self.assertIn((indirect, second), roots)
        self.assertEqual(set(c.gc(0)), {first, second})
        self.assertEqual(c.gc(2), [])
        os.unlink(direct)
        os.unlink(indirect)
        self.assertEqual(set(c.gc(2)), {first, second})

    def test_byte_directory_and_limited_gc(self):
        self.start("--disable-deduplication")
        c = self.client()
        name = b"file-\xff"
        parts = ["nix-archive-1", "(", "type", "directory", "entry", "(", "name", name,
                 "node", "(", "type", "regular", "contents", b"raw", ")", ")", ")"]
        archive = b"".join(map(blob, parts))
        path = c.upload("tree", archive)
        with open(os.path.join(os.fsencode(path), name), "rb") as stream:
            self.assertEqual(stream.read(), b"raw")
        self.assertTrue(c.call(16, blob(path) + word(0)).startswith(archive))
        c.assert_word(1)
        self.assertEqual(c.gc(3, [path]), [path])
        self.assertFalse(Path(path).exists())
        self.assertFalse(list(self.store.glob("tmp-*")))
        items = {c.add(label, os.urandom(65536)) for label in ("one", "two")}
        self.assertEqual(c.gc(2, limit=0), [])
        deleted = set(c.gc(2, limit=1))
        self.assertEqual(len(deleted), 1)
        self.assertEqual(set(c.gc(1)), items - deleted)

    def test_limited_gc_with_deduplication(self):
        self.start()
        c = self.client()
        items = {c.add(name, os.urandom(65536)) for name in ("one", "two", "three")}
        sizes = {name: os.stat(name).st_blocks * 512 for name in items}
        self.assertTrue(all(os.stat(name).st_nlink == 2 for name in items))
        deleted, freed = c.collect(2, limit=1)
        self.assertEqual(len(deleted), 1)
        self.assertEqual(freed, sizes[deleted[0]])
        self.assertEqual(set(c.gc(1)), items - set(deleted))
        self.assertEqual(len(list((self.store / ".links").iterdir())), 2)
        self.assertEqual(c.collect(2)[1] + freed, sum(sizes.values()))
        data = os.urandom(65536)
        shared = {c.add(name, data) for name in ("left", "right")}
        stats = os.stat(next(iter(shared)))
        self.assertEqual(stats.st_nlink, 3)
        deleted, freed = c.collect(2, limit=1)
        self.assertEqual(set(deleted), shared)
        self.assertEqual(freed, stats.st_blocks * 512)
        self.assertEqual(list((self.store / ".links").iterdir()), [])

    def test_limited_gc_preserves_external_links(self):
        self.start("--disable-deduplication")
        c = self.client()
        data = os.urandom(65536)
        items = {c.add(name, data) for name in ("one", "two")}
        for path in items:
            os.link(path, self.top / Path(path).name)
        deleted, freed = c.collect(2, limit=1)
        self.assertEqual(set(deleted), items)
        self.assertEqual(freed, 0)
        for path in items:
            self.assertEqual((self.top / Path(path).name).read_bytes(), data)

    def test_optimize_store(self):
        self.start("--disable-deduplication")
        c = self.client()
        data = bytes(range(256)) * 256
        plain = Path(c.add("plain", data))
        copy = Path(c.upload("copy", nar(data)))
        executable = Path(c.upload("executable", nar(data, True)))
        self.assertFalse(plain.samefile(copy))
        for _ in range(2):
            c.call(34)
            c.assert_word(1)
            self.assertTrue(plain.samefile(copy))
            self.assertFalse(plain.samefile(executable))
            self.assertEqual(plain.stat().st_nlink, 3)
            self.assertEqual(executable.stat().st_nlink, 2)
            for path, mode in ((plain, 0o444), (copy, 0o444), (executable, 0o555)):
                self.assertEqual(path.stat().st_mode & 0o777, mode)
                self.assertEqual(path.read_bytes(), data)
            c.call(35, word(1) + word(0))
            c.assert_word(0)
        self.assertEqual(c.gc(3, [str(copy)]), [str(copy)])
        self.assertEqual(plain.read_bytes(), data)
        self.assertEqual(plain.stat().st_nlink, 2)

    def test_gc_derivation_retention(self):
        self.start("--disable-chroot")
        c = self.client()
        shell = c.upload("bash", nar(Path(shutil.which("bash")).read_bytes(), True))
        drv, out = self.recipe(c, shell, "retention", 'echo ok > "$out"')
        c.call(9, strings([drv]) + word(0))
        c.assert_word(1)
        root = self.top / "state/gcroots/keep"
        all_paths = {shell, drv, out}
        for target, option, enabled, expected in (
            (out, "gc-keep-derivations", True, all_paths),
            (out, "gc-keep-derivations", False, {out}),
            (drv, "gc-keep-outputs", True, all_paths),
            (drv, "gc-keep-outputs", False, {drv, shell}),
        ):
            with self.subTest(target=target, option=option, enabled=enabled):
                root.symlink_to(target)
                c.options([(option, str(enabled).lower())], substitutes=False)
                self.assertEqual(set(c.gc(0)), expected)
                self.assertEqual(set(c.gc(1)), all_paths - expected)
                root.unlink()
        self.assertEqual(set(c.gc(2)), all_paths)

    def test_gc_batches(self):
        self.start()
        c = self.client()
        base = c.add("input", "input")
        kept = c.add("live-output", "keep", [base])
        (self.top / "state/gcroots/keep").symlink_to(kept)
        items = {c.add(f"item-{i}", "temporary", [base]) for i in range(520)}
        first, last = min(items), max(items)
        items.add(c.add("references", "temporary", [first, last]))
        self.assertEqual(set(c.gc(0)), {base, kept})
        removed = c.gc(2)
        self.assertEqual(removed, sorted(items))
        c.call(23)
        self.assertEqual(c.items(), sorted([base, kept]))
        self.assertTrue(all(not Path(path).exists() for path in items))

    def test_untrusted(self):
        with socket.socket() as reserve:
            reserve.bind(("127.0.0.1", 0))
            host, port = reserve.getsockname()
        self.start(f"--listen={host}:{port}", "--listen=" + self.socket + "-other")
        self.client(self.socket + "-other")
        c = self.client((host, port))
        c.options([("build-use-substitutes", "true")])
        for action in (lambda: c.gc(0), lambda: c.call(35, word(1) * 2),
                       lambda: c.call(9, strings([]) + word(1))):
            with self.assertRaises(ProtocolError):
                action()
        c.call(81)
        self.assertEqual(c.items(), [])

    def test_session_client_id(self):
        def check(server, socket_path):
            master = Path(f"/proc/{server.pid}")
            original = (master / "cmdline").read_bytes()
            self.client(str(socket_path))
            session, = (master / "task" / str(server.pid) / "children").read_text().split()
            args = Path(f"/proc/{session}/cmdline").read_bytes().split(b"\0")
            self.assertEqual(os.path.basename(args[0]), b"guix-daemon")
            self.assertEqual(args[1], str(os.getpid()).encode())
            self.assertEqual((master / "cmdline").read_bytes(), original)

        check(self.start(), self.socket)
        default = self.top / "state/daemon-socket/socket"
        server = subprocess.Popen([DAEMON], env=self.env)
        self.addCleanup(self.stop, server)
        for _ in range(300):
            if default.is_socket():
                break
            time.sleep(0.01)
        check(server, default)

    def test_socket_activation(self):
        report = self.top / "activation"
        helper = self.top / "guix"
        helper.write_text(f"""#!{shutil.which("bash")}
set -eu
test "$1" = offload
read -r request
test -z "${{LISTEN_PID-}}${{LISTEN_FDS-}}${{LISTEN_FDNAMES-}}"
printf '%s' "$GUIX_DAEMON_SOCKET" > "{report}"
echo '# decline'
""")
        helper.chmod(0o700)
        self.env.update(GUIX=str(helper), GUIX_DAEMON_SOCKET=self.socket + "-inherited", LISTEN_FDNAMES="guix")
        with socket.socket(socket.AF_UNIX) as listener:
            listener.bind(self.socket)
            listener.listen(8)
            fd = listener.fileno()
            child = subprocess.Popen(
                [sys.executable, "-c",
                 "import os,sys\n"
                 "os.dup2(int(sys.argv[1]),3)\n"
                 "os.set_inheritable(3, True)\n"
                 "os.environ.update(LISTEN_PID=str(os.getpid()), LISTEN_FDS='1')\n"
                 "os.execv(sys.argv[2], sys.argv[2:])",
                 str(fd), DAEMON, "--listen", self.socket + "-unused", "--no-substitutes", "--max-jobs=0"],
                pass_fds=(fd,), env=self.env)
            self.addCleanup(self.stop, child)
            c = self.client()
            path = c.add("activated", b"hello")
            self.assertEqual(Path(path).read_bytes(), b"hello")
            self.assertFalse(Path(self.socket + "-unused").exists())
            self.declined_offload(c, shutil.which("bash"))
            self.assertEqual(report.read_text(), self.socket)

    def test_substitute_recovery(self):
        archive = nar(b"contents")
        resources = {}
        base = self.http(resources)
        self.forbid_guix()
        self.env["GUIX_ALLOW_UNAUTHENTICATED_SUBSTITUTES"] = "yes"
        self.start("--max-silent-time=1", "--max-jobs=0", "--substitute-urls=" + base, substitutes=True)
        c = self.client()
        c.options()
        release = threading.Event()
        self.addCleanup(release.set)

        def partial(handler):
            handler.send_response(200)
            handler.send_header("Content-Length", str(len(archive)))
            handler.end_headers()
            handler.wfile.write(archive[:64])
            if handler.path == "/silent":
                release.wait(5)

        def publish(name, data, locations=None, size=len(archive)):
            path = store_path(self.store, "text", digest(b"contents"), name)
            body = (f"StorePath: {path}\nNarHash: sha256:{digest(archive)}\n"
                    f"NarSize: {size}\nReferences: \n")
            for url in locations or [name]:
                body += f"URL: {url}\nCompression: none\n"
            resources["/" + Path(path).name[:32] + ".narinfo"] = body.encode()
            resources["/" + name] = data
            return path

        for name, data, error, status in (("truncated", partial, "end-of-file", 1),
                                          ("silent", partial, "inactivity", 101),
                                          ("trailing", archive + b"x", "declared size|trailing", 1),
                                          ("corrupt", nar(b"CONTENTS"), "hash mismatch", 1)):
            path = publish(name, data)
            with self.assertRaisesRegex(ProtocolError, error) as failure:
                c.call(10, blob(path))
            self.assertEqual(failure.exception.status, status)
            if status == 101:
                self.assertIn(f"@ substituter-failed {path} timeout\n".encode(), c.logs)
            c.call(1, blob(path))
            c.assert_word(0)
            self.assertFalse(Path(path).exists())
            self.assertFalse(Path(path + ".lock").exists())
            self.assertFalse(list(self.store.glob("tmp-*")))
        release.set()
        path = publish("healthy", archive, ["absent", "healthy"])
        c.call(10, blob(path))
        c.assert_word(1)
        self.assertEqual(Path(path).read_bytes(), b"contents")
        self.assertIn(f"@ substituter-succeeded {path}\n".encode(), c.logs)

    def test_compressed_substitutes(self):
        resources = {}
        base = self.http(resources)
        self.forbid_guix()
        self.env["GUIX_ALLOW_UNAUTHENTICATED_SUBSTITUTES"] = "yes"
        self.start("--substitute-urls=" + base, substitutes=True)
        c = self.client()
        raw = os.urandom(512 * 1024 + 17) + b"A" * 131072
        archive = nar(raw, True)
        for method, data in (
                ("none", archive), ("gzip", gzip.compress(archive)), ("xz", lzma.compress(archive)),
                ("bzip2", bz2.compress(archive)),
                ("lzip", subprocess.check_output(["lzip", "-c"], input=archive)),
                ("zstd", subprocess.check_output(["zstd", "-q", "-c"], input=archive))):
            path = store_path(self.store, "source", digest(archive), method)
            meta = "/" + Path(path).name[:32] + ".narinfo"
            resources[meta] = (f"StorePath: {path}\nNarHash: sha256:{digest(archive)}\n"
                               f"NarSize: {len(archive)}\nReferences: \nURL: {method}\nCompression: {method}\n").encode()
            for issue, damaged in (("truncated", data[:-1]), ("trailing", data + b"x")):
                with self.subTest(compression=method, issue=issue):
                    resources["/" + method] = damaged
                    with self.assertRaises(ProtocolError):
                        c.call(10, blob(path))
                    c.call(1, blob(path))
                    c.assert_word(0)
                    self.assertFalse(Path(path).exists())
                    self.assertFalse(Path(path + ".lock").exists())
                    self.assertFalse(list(self.store.glob("tmp-*")))
            resources[meta] += f"FileSize: {len(data)}\nFileHash: sha256:{digest(data)}\n".encode()
            resources["/" + method] = data
            with self.subTest(compression=method):
                c.call(10, blob(path))
                c.assert_word(1)
                self.assertEqual(Path(path).read_bytes(), raw)
                self.assertEqual(Path(path).stat().st_mode & 0o777, 0o555)
                c.call(16, blob(path) + word(0))
                c.assert_word(1)
                self.assertFalse(list(self.store.glob("tmp-*")))

    def test_substitute_miss_cache(self):
        resources = {}
        base = self.http(resources)
        self.forbid_guix()
        self.env.pop("GUIX_ALLOW_UNAUTHENTICATED_SUBSTITUTES", None)
        self.start("--substitute-urls=" + base, substitutes=True)
        c = self.client()
        requests = []

        def missing(handler):
            requests.append(handler.path)
            handler.send_response(status)
            handler.send_header("Cache-Control", control)
            handler.send_header("Age", str(age))
            handler.send_header("Content-Length", "0")
            handler.end_headers()

        for i, (status, control, age, cached) in enumerate((
                (404, "public, max-age=60", 10, True),
                (410, 'extension="a, no-cache", MAX-AGE="60"', 10, True),
                (410, "max-age=60", 60, False),
                (404, "no-store", 0, False),
                (410, "max-age=60, private", 0, False),
                (404, "max-age=-1", 0, False),
                (404, "max-age = 0", 0, False),
                (404, "public, x-max-age=600, max-age=0", 0, False),
                (410, "max-age=60, max-age=0", 0, False),
                (503, "max-age=60", 0, False))):
            with self.subTest(status=status, control=control, age=age):
                path = store_path(self.store, "source", digest(b"absent"), f"absent-{i}")
                info = "/" + Path(path).name[:32] + ".narinfo"
                resources[info] = missing
                for _ in range(2):
                    c.call(3, blob(path))
                    c.assert_word(0)
                self.assertEqual(requests.count(info), 1 if cached else 2)
                if cached:
                    entry, = (self.top / "cache").rglob(digest((base + info).encode()))
                    expired = time.time() - 55
                    os.utime(entry, (expired, expired))
                    c.call(3, blob(path))
                    c.assert_word(0)
                    self.assertEqual(requests.count(info), 2)

    def test_batch_substitute_query(self):
        directory = self.top / "cache-server"
        directory.mkdir()
        self.forbid_guix()
        self.env["GUIX_ALLOW_UNAUTHENTICATED_SUBSTITUTES"] = "yes"
        self.start("--substitute-urls=" + directory.as_uri(), substitutes=True)
        c = self.client()
        archive = nar(b"batch")
        paths = [store_path(self.store, "source", digest(archive), f"batch-{i}") for i in range(513)]
        available = paths[::2]
        for path in available:
            (directory / (Path(path).name[:32] + ".narinfo")).write_text(
                f"StorePath: {path}\nNarSize: {len(archive)}\nNarHash: sha256:{digest(archive)}\n"
                "References: \nURL: item.nar\nCompression: none\n")
        for batch in (paths + paths[:3], paths[::-1]):
            c.call(32, strings(batch))
            self.assertEqual(c.items(), sorted(available))

    def test_local_substitute(self):
        directory = self.top / "cache-server"
        directory.mkdir()
        self.forbid_guix()
        self.env["GUIX_ALLOW_UNAUTHENTICATED_SUBSTITUTES"] = "yes"
        self.start("--substitute-urls=" + directory.as_uri(), substitutes=True)
        c = self.client()
        data = os.urandom(512 * 1024 + 5)
        archive = nar(data)
        path = store_path(self.store, "source", digest(archive), "from-file")
        name = Path(path).name[:32] + ".narinfo"
        description = (f"StorePath: {path}\nNarSize: {len(archive)}\nNarHash: sha256:{digest(archive)}\n"
                       "References: \nURL: missing\nCompression: zstd\nURL: item.nar\nCompression: none\n"
                       f"FileSize: {len(archive)}\nFileHash: sha256:")
        (directory / "item.nar").write_bytes(archive)
        (directory / name).write_text(description + "0" * 64 + "\n")
        with self.assertRaisesRegex(ProtocolError, "compressed file hash mismatch"):
            c.call(10, blob(path))
        self.assertFalse(Path(path).exists())
        (directory / name).write_text(description + digest(archive) + "\n")
        c.call(10, blob(path))
        c.assert_word(1)
        self.assertEqual(Path(path).read_bytes(), data)

    def test_parallel_substitute_streams(self):
        resources = {}
        base = self.http(resources)
        self.forbid_guix()
        self.env["GUIX_ALLOW_UNAUTHENTICATED_SUBSTITUTES"] = "yes"
        self.start("--max-jobs=2", "--substitute-urls=" + base, substitutes=True)
        c = self.client()
        payload = os.urandom(2 * 1024 * 1024 + 13)
        large = gzip.compress(nar(payload))
        started, drained, release = (threading.Event() for _ in range(3))
        self.addCleanup(release.set)

        def publish(name, raw, refs=()):
            path = store_path(self.store, "text" + "".join(":" + ref for ref in refs), digest(raw), name)
            refs = " ".join(Path(ref).name for ref in refs)
            resources["/" + Path(path).name[:32] + ".narinfo"] = (
                f"StorePath: {path}\nNarHash: sha256:{digest(nar(raw))}\nNarSize: {len(nar(raw))}\n"
                f"References: {refs}\nURL: {name}\nCompression: gzip\n").encode()
            return path

        def slow(handler):
            handler.send_response(200)
            handler.send_header("Content-Length", str(len(large)))
            handler.end_headers()
            handler.wfile.write(large[:4096])
            started.set()
            if drained.wait(5):
                handler.wfile.write(large[4096:])

        def fast(handler):
            started.wait(5)
            handler.send_response(200)
            handler.send_header("Content-Length", str(len(large)))
            handler.end_headers()
            handler.wfile.write(large)
            drained.set()

        def blocked(handler):
            started.set()
            release.wait(5)

        first = publish("first", payload)
        second = publish("second", payload)
        a, b = sorted([first, second])
        resources["/" + Path(a).name[33:]] = slow
        resources["/" + Path(b).name[33:]] = fast
        goal = publish("goal", b"done", [a, b])
        resources["/goal"] = gzip.compress(nar(b"done"))
        c.call(10, blob(goal))
        c.assert_word(1)
        self.assertTrue(drained.is_set())
        self.assertEqual(Path(a).read_bytes(), payload)
        self.assertEqual(Path(b).read_bytes(), payload)
        self.assertTrue(Path(a).samefile(b))
        self.assertEqual(Path(goal).read_bytes(), b"done")
        started.clear()
        cancelled = publish("cancelled", b"data")
        resources["/cancelled"] = blocked
        other = self.client()
        other.sock.sendall(word(10) + blob(cancelled))
        self.assertTrue(started.wait(5))
        other.close()
        for _ in range(200):
            if not Path(cancelled + ".lock").exists() and not list(self.store.glob("tmp-*")):
                break
            time.sleep(0.01)
        self.assertFalse(Path(cancelled + ".lock").exists())
        self.assertFalse(list(self.store.glob("tmp-*")))
        self.assertFalse(Path(cancelled).exists())
        release.set()
        resources["/cancelled"] = gzip.compress(nar(b"data"))
        c.call(10, blob(cancelled))
        c.assert_word(1)
        self.assertEqual(Path(cancelled).read_bytes(), b"data")

    def test_malformed(self):
        self.start()
        for frame in (word(2**32), word(1) + word(1) + b"bad pad!", word(999)):
            c = self.client()
            c.sock.sendall(frame)
            with self.assertRaises((ProtocolError, struct.error)):
                c.finish()
        for name in (b"..", b"/absolute", b"a/b", b"\0"):
            c = self.client()
            tree = b"".join(map(blob, [b"nix-archive-1", b"(", b"type", b"directory", b"entry", b"(", b"name", name]))
            with self.assertRaises(ProtocolError):
                c.upload("bad", tree)
        c = self.client()
        self.assertEqual(Path(c.add("ok", b"ok")).read_bytes(), b"ok")

    def test_truncated_derivation(self):
        self.start()
        c = self.client()
        for body in ('Derive([(', 'Derive([],[],["未结束\\', 'Derive([],[],[],"x","y",["a",',
                     'Derive([],[],[],"x","y",[],[("key","value")'):
            with self.subTest(body=body), self.assertRaisesRegex(ProtocolError, "error parsing derivation"):
                c.add("truncated.drv", body)
        c.call(23)
        self.assertEqual(c.items(), [])

    def test_derivation_without_outputs(self):
        self.start("--disable-chroot")
        c = self.client()
        shell = c.upload("bash", nar(Path(shutil.which("bash")).read_bytes(), True))
        body = f'Derive([],[],["{shell}"],"x86_64-linux","{shell}",["-c","exit 41"],[])'
        drv = c.add("composed.drv", body, [shell])
        for op in (22, 28):
            c.call(op, blob(drv))
            self.assertEqual(c.items(), [])
        c.call(9, strings([drv]) + word(0))
        c.assert_word(1)
        c.call(5, blob(drv))
        self.assertEqual(c.items(), [shell])

    def test_repair_rollback(self):
        self.start("--disable-chroot")
        c = self.client()
        shell = c.upload("bash", nar(Path(shutil.which("bash")).read_bytes(), True))
        drv, output = self.recipe(c, shell, "repair", 'echo ok > "$out"')
        c.call(9, strings([drv]) + word(0))
        c.assert_word(1)
        path = Path(output)
        path.chmod(0o644)
        path.write_text("corrupt")
        path.chmod(0o444)
        before = path.stat().st_ino
        with contextlib.closing(sqlite3.connect(self.top / "db/db.sqlite")) as db:
            db.execute("CREATE TRIGGER reject_repair BEFORE UPDATE ON ValidPaths BEGIN SELECT RAISE(ABORT, 'test rollback'); END")
            with self.assertRaisesRegex(ProtocolError, "test rollback"):
                c.call(9, strings([drv]) + word(1))
            self.assertEqual(path.stat().st_ino, before)
            self.assertEqual(path.read_text(), "corrupt")
            self.assertEqual(path.stat().st_mode & 0o777, 0o444)
            self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])
            db.execute("DROP TRIGGER reject_repair")
        c.call(9, strings([drv]) + word(1))
        c.assert_word(1)
        self.assertEqual(path.read_text(), "ok\n")
        self.assertFalse(list(self.store.glob("tmp-*")))

    def test_repair_closure(self):
        self.start("--disable-chroot")
        c = self.client()
        shell = c.upload("bash", nar(Path(shutil.which("bash")).read_bytes(), True))
        dep, source = self.recipe(c, shell, "dep", 'echo dep > "$out"')
        c.call(9, strings([dep]) + word(0))
        c.assert_word(1)
        drv, output = self.recipe(c, shell, "my-app", f'echo {source} > "$out"', [source])
        c.call(9, strings([drv]) + word(0))
        c.assert_word(1)
        app = Path(output).stat().st_ino
        Path(source).unlink()
        c.call(9, strings([drv]) + word(1))
        c.assert_word(1)
        self.assertEqual(Path(output).stat().st_ino, app)
        self.assertEqual(Path(source).read_text(), "dep\n")
        Path(source).chmod(0o644)
        Path(source).write_text("broken")
        c.call(35, word(1) + word(0))
        c.assert_word(1)
        c.call(35, word(1) + word(1))
        c.assert_word(0)
        self.assertEqual(Path(source).read_text(), "dep\n")
        c.call(35, word(1) + word(0))
        c.assert_word(0)

    def test_repair_deduplicated_outputs(self):
        self.start("--disable-chroot")
        c = self.client()
        shell = c.upload("bash", nar(Path(shutil.which("bash")).read_bytes(), True))
        a, b = [self.recipe(c, shell, name, 'printf "%8192s" ok > "$out"')
                for name in ("left", "right")]
        c.call(9, strings([a[0], b[0]]) + word(0))
        c.assert_word(1)
        original, sibling = Path(a[1]), Path(b[1])
        expected = original.read_bytes()
        self.assertTrue(original.samefile(sibling))
        for damage in (b"x" * len(expected), b"short"):
            original.chmod(0o644)
            original.write_bytes(damage)
            original.chmod(0o444)
            c.call(9, strings([a[0]]) + word(1))
            c.assert_word(1)
            self.assertEqual(original.read_bytes(), expected)
            self.assertEqual(sibling.read_bytes(), damage)
            c.call(35, word(1) + word(1))
            c.assert_word(0)
            self.assertEqual(sibling.read_bytes(), expected)
            self.assertTrue(original.samefile(sibling))
        self.assertTrue(original.samefile(c.add("same", expected)))

    def multi_output(self, c, builder, name, script, outputs=("lib", "out")):
        script = json.dumps(script)
        shell = json.dumps(builder)

        def encode(paths):
            fields = ",".join(f'("{key}","{paths.get(key, "")}","","")' for key in outputs)
            env = ",".join(f'("{key}","{paths.get(key, "")}")' for key in outputs)
            return (f'Derive([{fields}],[],[{shell}],"x86_64-linux",{shell},'
                    f'["-c",{script}],[{env}])').encode()

        hashed = digest(encode({}))
        paths = {key: store_path(self.store, "output:" + key, hashed, name if key == "out" else name + "-" + key)
                 for key in outputs}
        drv = c.add(name + ".drv", encode(paths), [builder])
        return drv, *paths.values()

    def test_sibling_repair(self):
        self.start("--disable-chroot")
        c = self.client()
        builder = c.upload("bash", nar(Path(shutil.which("bash")).read_bytes(), True))
        script = 'echo library > "$lib"; printf "%65527s" _ > "$out"; echo "${lib##*/}" >> "$out"'
        drv, lib, out = self.multi_output(c, builder, "paired", script)
        c.call(9, strings([drv]) + word(0))
        c.assert_word(1)
        c.call(5, blob(out))
        self.assertEqual(c.items(), [lib])
        before = Path(out).stat().st_ino
        Path(lib).unlink()
        c.call(9, strings([drv + "!lib"]) + word(1))
        c.assert_word(1)
        self.assertEqual(Path(lib).read_text(), "library\n")
        self.assertEqual(Path(out).stat().st_ino, before)
        c.call(9, strings([drv]) + word(2))
        c.assert_word(1)

    def test_multi_output_rollback(self):
        self.start("--disable-chroot")
        c = self.client()
        shell = c.upload("bash", nar(Path(shutil.which("bash")).read_bytes(), True))
        script = 'echo library > "$lib"; echo "$lib" > "$out"'
        drv, lib, out = self.multi_output(c, shell, "atomic", script)
        request = strings([drv]) + word(0)
        with contextlib.closing(sqlite3.connect(self.top / "db/db.sqlite")) as db:
            db.execute("""CREATE TRIGGER reject_second BEFORE INSERT ON ValidPaths
                          WHEN EXISTS (SELECT 1 FROM ValidPaths WHERE deriver = NEW.deriver)
                          BEGIN SELECT RAISE(ABORT, '拒绝登记第二个输出'); END""")
            with self.assertRaisesRegex(ProtocolError, "拒绝登记第二个输出"):
                c.call(9, request)
            self.assertEqual(db.execute("SELECT path FROM ValidPaths WHERE deriver=?", (drv,)).fetchall(), [])
            self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])
            db.execute("DROP TRIGGER reject_second")
        for path in (lib, out):
            self.assertFalse(Path(path).exists())
            self.assertFalse(Path(path + ".lock").exists())
        self.assertFalse(list(self.store.glob("tmp-*")))
        c.call(9, request)
        c.assert_word(1)
        self.assertEqual(Path(lib).read_text(), "library\n")
        self.assertEqual(Path(out).read_text(), lib + "\n")
        c.call(5, blob(out))
        self.assertEqual(c.items(), [lib])

    def test_repeated_build_and_check(self):
        self.start("--disable-chroot", "--rounds=2")
        c = self.client()
        shell = c.upload("bash", nar(Path(shutil.which("bash")).read_bytes(), True))
        marker = self.top / "marker"
        script = f'if [[ -e "{marker}" ]]; then echo second; else echo first; fi > "$out"; echo run >> "{marker}"'
        drv, out = self.recipe(c, shell, "rounds", script)
        with self.assertRaisesRegex(ProtocolError, "differs from previous round"):
            c.call(9, strings([drv]) + word(0))
        self.assertEqual(marker.read_text(), "run\nrun\n")
        self.assertFalse(Path(out).exists())
        c.call(1, blob(out))
        c.assert_word(0)
        c.call(9, strings([drv]) + word(0))
        c.assert_word(1)
        self.assertEqual(marker.read_text(), "run\n" * 4)
        self.assertEqual(Path(out).read_text(), "second\n")
        before = Path(out).stat().st_ino
        marker.unlink()
        with self.assertRaisesRegex(ProtocolError, "differs"):
            c.call(9, strings([drv]) + word(2))
        self.assertEqual(marker.read_text(), "run\n")
        self.assertEqual(Path(out).stat().st_ino, before)
        self.assertEqual(Path(out).read_text(), "second\n")
        c.call(35, word(1) + word(0))
        c.assert_word(0)

    def test_reference_boundaries(self):
        self.start("--disable-chroot")
        c = self.client()
        builder = c.upload("bash", nar(Path(shutil.which("bash")).read_bytes(), True))
        refs = [c.add(f"input-{i}", str(i)) for i in range(36)]
        data = bytearray()
        for i, ref in enumerate(refs[:32]):
            start = (i + 1) * 65536 - i
            data.extend(b"a" * (start - len(data)))
            data.extend(Path(ref).name[:32].encode())
        for ref in refs[32:34]:
            data.extend(Path(ref).name[:32].encode())
        data.extend(Path(refs[34]).name[:31].encode())
        data.extend(b"!")
        data.extend(Path(refs[35]).name[1:32].encode())
        contents = c.add("contents", bytes(data))
        drv, path = self.recipe(c, builder, "references", f'printf %s "$(<{contents})" > "$out"',
                                [contents, *refs])
        c.call(9, strings([drv]) + word(0))
        c.assert_word(1)
        self.assertEqual(Path(path).read_bytes(), data)
        c.call(5, blob(path))
        self.assertEqual(c.items(), sorted(refs[:34]))

    def test_shared_output_dependencies(self):
        self.start("--disable-chroot")
        c = self.client()
        builder = c.upload("bash", nar(Path(shutil.which("bash")).read_bytes(), True))
        keys = ("a", "b", "lib", "out")
        script = 'echo "$lib" > "$lib"; echo "$lib" > "$a"; echo "$lib" > "$b"; echo "$a $b" > "$out"'
        drv, a, b, lib, out = self.multi_output(c, builder, "shared", script, keys)
        c.call(9, strings([drv]) + word(0))
        c.assert_word(1)
        for path, references in ((a, [lib]), (b, [lib]), (lib, [lib]), (out, sorted([a, b]))):
            c.call(5, blob(path))
            self.assertEqual(c.items(), references)
        script = 'echo "$a" > "$lib"; echo "$b" > "$a"; echo "$lib" > "$b"; echo independent > "$out"'
        drv, *paths = self.multi_output(c, builder, "indirect-cycle", script, keys)
        with self.assertRaisesRegex(ProtocolError, "cycle in references"):
            c.call(9, strings([drv]) + word(0))
        self.assertFalse(any(Path(path).exists() for path in paths))
        c.call(31, strings(paths))
        self.assertEqual(c.items(), [])

    def test_cycles(self):
        self.start("--disable-chroot")
        c = self.client()
        builder = c.upload("bash", nar(Path(shutil.which("bash")).read_bytes(), True))
        script = 'echo "$out" > "$lib"; echo "$lib" > "$out"'
        drv, lib, out = self.multi_output(c, builder, "cyclic", script)
        with self.assertRaisesRegex(ProtocolError, "cycle"):
            c.call(9, strings([drv]) + word(0))
        self.assertFalse(Path(lib).exists() or Path(out).exists())
        c.call(31, strings([lib, out]))
        self.assertEqual(c.items(), [])
        drv, output = self.recipe(c, builder, "self", 'echo "$out" > "$out"')
        c.call(9, strings([drv]) + word(0))
        c.assert_word(1)
        c.call(5, blob(output))
        self.assertEqual(c.items(), [output])

    def test_gzip(self):
        self.build("gzip", gzip.open)

    def test_builder_descendants(self):
        self.start("--disable-chroot", "--timeout=4")
        c = self.client()
        shell = c.upload("bash", nar(Path(shutil.which("bash")).read_bytes(), True))
        script = '(while :; do :; done) & echo done > "$out"; echo before-exit'
        drv, output = self.recipe(c, shell, "background", script)
        c.call(9, strings([drv]) + word(0))
        c.assert_word(1)
        self.assertEqual(Path(output).read_text(), "done\n")
        self.assertIn(b"before-exit", c.logs)

    def test_offload_failure_classes(self):
        helper = self.top / "hook"
        result = self.top / "exit-code"
        helper.write_text(f"""#!{shutil.which("bash")}
set -eu
test "$1" = offload
read -r request
echo '# accept'
read -r inputs
read -r outputs
exit "$(<"{result}")"
""")
        helper.chmod(0o700)
        self.env.update(GUIX=str(helper))
        self.start("--disable-chroot", "--cache-failures", "--max-jobs=0", offload=True)
        c = self.client()
        c.options(substitutes=False, offload=True)
        shell = c.upload("bash", nar(Path(shutil.which("bash")).read_bytes(), True))
        drv, output = self.recipe(c, shell, "remote-failure", "exit 32")
        for code, status, event in ((23, 1, f"@ hook-failed {drv} - {23 << 8} "),
                                    (101, 101, f"@ build-failed {drv} - timeout"),
                                    (100, 100, f"@ build-failed {drv} - 1 ")):
            c.logs.clear()
            result.write_text(str(code))
            with self.assertRaises(ProtocolError) as failure:
                c.call(9, strings([drv]) + word(0))
            self.assertEqual(failure.exception.status, status)
            self.assertIn(event.encode(), c.logs)
            c.call(24)
            self.assertEqual(c.items(), [output] if code == 100 else [])

    def test_concurrent_builds(self):
        self.start("--disable-chroot", "--timeout=5", "--max-jobs=2")
        c = self.client()
        shell = c.upload("bash", nar(Path(shutil.which("bash")).read_bytes(), True))
        goals = []
        for name, other in (("first", "second"), ("second", "first")):
            script = (f'echo ready > "{self.top}/{name}"; '
                      f'while [[ ! -f "{self.top}/{other}" ]]; do :; done; echo {name} > "$out"')
            goals.append(self.recipe(c, shell, name, script))
        c.call(9, strings([drv for drv, _ in goals]) + word(0))
        c.assert_word(1)
        self.assertEqual([Path(out).read_text() for _, out in goals], ["first\n", "second\n"])

    def test_concurrent_clients(self):
        self.start("--disable-chroot", "--timeout=8")
        first, second = self.client(), self.client()
        shell = first.upload("bash", nar(Path(shutil.which("bash")).read_bytes(), True))
        count = self.top / "invocations"
        release = self.top / "release"
        script = f'echo once >> "{count}"; while [[ ! -e "{release}" ]]; do :; done; echo ok > "$out"'
        drv, output = self.recipe(first, shell, "one-output", script)
        for client in (first, second):
            client.sock.sendall(word(9) + strings([drv]) + word(0))
        self.await_path(count)
        release.touch()
        for client in (first, second):
            client.finish()
            client.assert_word(1)
        self.assertEqual(count.read_text(), "once\n")
        self.assertEqual(Path(output).read_text(), "ok\n")

    def await_path(self, path, present=True):
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if path.exists() == present:
                return
            time.sleep(0.01)
        self.fail(f"等待文件状态超时 {path}，期望存在={present}")

    def test_disconnect(self):
        self.start("--disable-chroot", "--timeout=8")
        c = self.client()
        observer = self.client()
        shell = c.upload("bash", nar(Path(shutil.which("bash")).read_bytes(), True))
        drv, output = self.recipe(c, shell, "interrupted", 'echo partial > "$out"; while :; do :; done')
        c.sock.sendall(word(9) + strings([drv]) + word(0))
        self.await_path(Path(output))
        c.close()
        self.await_path(Path(output + ".lock"), False)
        observer.call(1, blob(output))
        observer.assert_word(0)
        self.assertFalse(Path(output).exists())

    def test_keep_going(self):
        self.start("--disable-chroot", "--cache-failures")
        c = self.client()
        c.options([("build-max-log-size", "8"), ("build-max-jobs", "2")], keep_going=True)
        shell = c.upload("bash", nar(Path(shutil.which("bash")).read_bytes(), True))
        bad, rejected = self.recipe(c, shell, "noisy", 'echo 1234567890; echo rejected > "$out"')
        good, kept = self.recipe(c, shell, "quiet", 'echo accepted > "$out"')
        with self.assertRaisesRegex(ProtocolError, "maximum log size") as failure:
            c.call(9, strings([bad, good]) + word(0))
        self.assertEqual(failure.exception.status, 101)
        self.assertIn(f"@ build-failed {bad} - timeout\n".encode(), c.logs)
        self.assertFalse(Path(rejected).exists())
        self.assertEqual(Path(kept).read_text(), "accepted\n")
        c.call(24)
        self.assertEqual(c.items(), [])

    def test_keep_going_after_cached_dependency(self):
        self.start("--disable-chroot", "--cache-failures")
        c = self.client()
        shell = c.upload("bash", nar(Path(shutil.which("bash")).read_bytes(), True))
        attempts = self.top / "attempts"
        bad, rejected = self.recipe(c, shell, "cached", f'echo attempt >> "{attempts}"; exit 42')
        with self.assertRaises(ProtocolError):
            c.call(9, strings([bad]) + word(0))
        c.call(24)
        self.assertEqual(c.items(), [rejected])
        child, blocked = self.recipe(c, shell, "dependent", 'echo wrong > "$out"',
                                     dependencies=[(bad, digest(Path(bad).read_bytes()))])
        good, kept = self.recipe(c, shell, "independent", 'echo ok > "$out"')
        missing = store_path(self.store, "text", digest(b"missing"), "missing.drv")
        c.options(keep_going=True, substitutes=False)
        with self.assertRaisesRegex(ProtocolError, "cached") as failure:
            c.call(9, strings([child, good, missing]) + word(0))
        self.assertEqual(failure.exception.status, 100)
        self.assertEqual(attempts.read_text(), "attempt\n")
        self.assertFalse(Path(blocked).exists())
        self.assertEqual(Path(kept).read_text(), "ok\n")
        self.assertIn(missing.encode(), c.logs)
        c.call(24)
        self.assertEqual(c.items(), [rejected])

    def test_bzip2(self):
        if os.getenv("GUIX_BZIP2") == "no":
            denied = subprocess.run([DAEMON, "--log-compression=bzip2", "--version"], env=self.env)
            self.assertNotEqual(denied.returncode, 0)
        else:
            self.build("bzip2", bz2.open)

    def test_plain(self):
        self.build("none", open)

    def build(self, compression, opener):
        self.socket = str(self.top / compression)
        self.start("--disable-chroot", "--cache-failures", "--log-compression=" + compression)
        c = self.client()
        c.options([("build-max-jobs", "2"), ("build-cores", "7"), ("multiplexed-build-output", "true")])
        shell = c.upload("bash", nar(Path(shutil.which("bash")).read_bytes(), True))
        drv, output = self.recipe(c, shell, "print-" + compression, 'echo here; echo "$NIX_BUILD_CORES" > "$out"')
        c.call(9, strings([drv + "!out"]) + word(0))
        c.assert_word(1)
        self.assertEqual(Path(output).read_text(), "7\n")
        self.assertIn(b"@ build-log ", c.logs)
        self.assertIn(b"@ build-succeeded ", c.logs)
        log = next((self.top / "logs/drvs").glob("*/*-print-" + compression + ".drv*"))
        with opener(log, "rb") as stream:
            self.assertEqual(stream.read(), b"here\n")
        c.call(9, strings([drv]) + word(2))
        c.assert_word(1)
        self.check_failure(c, shell, "no-output", "exit 0", 1)
        self.check_failure(c, shell, "non-zero", "exit 33", 100)

    def check_failure(self, c, shell, name, script, status):
        bad, missing = self.recipe(c, shell, name, script)
        with self.assertRaises(ProtocolError) as error:
            c.call(9, strings([bad]) + word(0))
        self.assertEqual(error.exception.status, status)
        c.call(24)
        self.assertIn(missing, c.items())
        c.logs.clear()
        with self.assertRaises(ProtocolError) as retry:
            c.call(9, strings([bad]) + word(0))
        self.assertEqual(retry.exception.status, 100)
        self.assertIn(f"@ build-failed {bad} - cached".encode(), c.logs)
        self.assertNotIn(b"@ build-started", c.logs)
        c.call(25, strings([bad]))
        c.assert_word(1)
        c.call(24)
        self.assertEqual(c.items(), [])



if __name__ == "__main__":
    unittest.main(verbosity=2)
