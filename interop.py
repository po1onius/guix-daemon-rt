from contextlib import closing
from concurrent.futures import ThreadPoolExecutor
from functools import partial
import hashlib
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
import os
from pathlib import Path
import shutil
import socket
import sqlite3
import subprocess
import sys
import threading
import time
import unittest

from test_support import setup_signing
from tests import DAEMON, DaemonBase, ProtocolError, base32, blob, digest, nar, store_path, strings, word

REFERENCE = Path(sys.argv.pop(1)).resolve()


class InteropTests(DaemonBase):
    def setUp(self):
        super().setUp()
        self.store.mkdir()
        self.config = Path(self.env["GUIX_CONFIGURATION_DIRECTORY"])
        self.config.mkdir()
        self.counter = 0

    def server(self, executable):
        self.counter += 1
        self.socket = str(self.top / f"instance-{self.counter}")
        self.env["GUIX_DAEMON_SOCKET"] = self.socket
        process = self.start("--disable-chroot", executable=executable)
        return self.client(), process

    def test_processes(self):
        c, master = self.server(DAEMON)
        shell = c.upload("bash", nar(Path(shutil.which("bash")).read_bytes(), True))
        ready = self.top / "ready"
        control = self.top / "control"
        os.mkfifo(control)
        script = f'echo ready > "{ready}"; read -r reply < "{control}"; echo "$reply" > "$out"'
        drv, output = self.recipe(c, shell, "observed", script)
        with control.open("r+b", buffering=0) as channel:
            c.sock.sendall(word(9) + strings([drv]) + word(0))
            for _ in range(500):
                if ready.is_file():
                    break
                time.sleep(0.01)
            self.assertTrue(ready.is_file())
            pid, = Path(f"/proc/{master.pid}/task/{master.pid}/children").read_text().split()
            report = subprocess.check_output([self.env["GUIX"], "processes"], env=self.env,
                                             text=True, timeout=30)
            session, = [entry.splitlines() for entry in report.split("\n\n")
                        if f"SessionPID: {pid}" in entry.splitlines()]
            self.assertIn(f"ClientPID: {os.getpid()}", session)
            self.assertIn(f"LockHeld: {output}.lock", session)
            self.assertTrue(any(line.startswith("ChildPID: ") for line in session))
            channel.write(b"ok\n")
            c.finish()
            c.assert_word(1)
        self.assertEqual(Path(output).read_text(), "ok\n")

    def test_name_diagnostics(self):
        def errors(daemon):
            c, _ = self.server(daemon)
            result = []
            for name in ("", ".dot", "bad/name", "we|rd/?!@", "two words"):
                with self.assertRaises(ProtocolError) as error:
                    c.add(name, b"data")
                result.append((error.exception.status, str(error.exception)))
            return result

        self.assertEqual(errors(DAEMON), errors(REFERENCE))

    @unittest.skipUnless(os.getenv("RATTLE_TEST_LARGE") == "yes", "需要至少 4 GiB 可用临时空间")
    def test_large_archive(self):
        c, server = self.server(DAEMON)
        pid, = Path(f"/proc/{server.pid}/task/{server.pid}/children").read_text().split()
        size = 2**32 + 7
        start = b"".join(map(blob, ["nix-archive-1", "(", "type", "regular", "contents"])) + word(size)
        end = b"trailer\0" + blob(")")
        block = os.urandom(1024 * 1024)
        expected = hashlib.sha256(start)
        c.sock.sendall(word(7) + blob("large") + word(1) * 2 + blob("sha256") + start)
        for _ in range(4096):
            c.sock.sendall(block)
            expected.update(block)
        c.sock.sendall(end)
        expected.update(end)
        c.finish()
        path = c.text()
        self.assertEqual(path, store_path(self.store, "source", expected.hexdigest(), "large"))
        meta = os.stat(path)
        self.assertEqual(meta.st_size, size)
        self.assertEqual(meta.st_nlink, 2)
        with open(path, "rb") as stream:
            stream.seek(2**32 - 4)
            self.assertEqual(stream.read(), block[-4:] + b"trailer")
        c.call(26, blob(path))
        self.assertEqual(c.text(), "")
        self.assertEqual(c.text(), expected.hexdigest())
        self.assertEqual(c.items(), [])
        c.number()
        archive_size = c.number()
        self.assertEqual(archive_size, len(start) + 2**32 + len(end))
        with closing(sqlite3.connect(self.top / "db/db.sqlite")) as db:
            row = db.execute("SELECT hash,narSize FROM ValidPaths WHERE path=?", (path,)).fetchone()
            self.assertEqual(row, ("sha256:" + expected.hexdigest(), archive_size))
        status = Path(f"/proc/{pid}/status").read_text().splitlines()
        peak = int(next(line for line in status if line.startswith("VmHWM:")).split()[1])
        print(f"归档 {archive_size} 字节，会话峰值内存 {peak} KiB", file=sys.stderr)
        self.assertEqual(c.collect(2, limit=1), ([path], meta.st_blocks * 512))
        self.assertFalse(Path(path).exists())
        self.assertEqual(list((self.store / ".links").iterdir()), [])

    def test_concurrent_gc(self):
        self.gc_during_writes(0)

    def test_mixed_gc(self):
        self.gc_during_writes(4)

    def gc_during_writes(self, original):
        observer, _ = self.server(DAEMON)
        peers = [self.client() for _ in range(16 - original)]
        if original:
            legacy, _ = self.server(REFERENCE)
            peers.append(legacy)
            peers.extend(self.client() for _ in range(original - 1))
        start = threading.Barrier(len(peers) + 1)
        payload = os.urandom(131107)
        archive = nar(payload)

        def writer(index, c):
            start.wait(15)
            paths = set()
            for i in range(48):
                common = c.upload(f"common-{i % 16}", archive)
                copy = c.add(f"copy-{index}-{i}", payload, [common])
                self.assertEqual(Path(copy).read_bytes(), payload)
                c.call(5, blob(copy))
                self.assertEqual(c.items(), [common])
                paths.update([common, copy])
            return paths

        with ThreadPoolExecutor(max_workers=len(peers)) as pool:
            jobs = [pool.submit(writer, index, c) for index, c in enumerate(peers)]
            start.wait(15)
            while True:
                self.assertEqual(observer.gc(2, limit=65536), [])
                if all(job.done() for job in jobs):
                    break
            paths = set.union(*(job.result() for job in jobs))
        self.assertEqual(len(paths), 16 + len(peers) * 48)
        self.assertEqual(set(observer.gc(0)), paths)
        self.assertEqual(len({os.stat(path).st_ino for path in paths}), 1)
        self.assertFalse(list(self.store.glob("*.lock")))
        self.assertFalse(list(self.store.glob("tmp-*")))
        for c in peers:
            c.close()
        for _ in range(500):
            if len(list((self.top / "state/temproots").iterdir())) == 1:
                break
            time.sleep(0.01)
        self.assertEqual(set(observer.gc(2)), paths)
        self.assertEqual(list((self.store / ".links").iterdir()), [])
        with closing(sqlite3.connect(self.top / "db/db.sqlite")) as db:
            self.assertEqual(db.execute("PRAGMA integrity_check").fetchone(), ("ok",))
            self.assertFalse(db.execute("PRAGMA foreign_key_check").fetchall())
            self.assertEqual(db.execute("SELECT count(*) FROM ValidPaths").fetchone(), (0,))

    def test_live_store(self):
        old, _ = self.server(REFERENCE)
        data = os.urandom(1_048_583)
        a = old.upload("from-old", nar(data, True))
        old.call(11, blob(a))
        old.assert_word(1)
        new, _ = self.server(DAEMON)
        new.call(4, blob(a))
        self.assertEqual(new.text(), digest(nar(data, True)))
        self.assertIn(a, new.gc(0))
        with self.assertRaises(ProtocolError):
            new.gc(3, [a])
        b = new.add("from-new", b"b", [a])
        new.call(11, blob(b))
        new.assert_word(1)
        old.call(6, blob(a))
        self.assertEqual(old.items(), [b])
        self.assertIn(b, old.gc(0))
        with self.assertRaises(ProtocolError):
            old.gc(3, [b])
        new.call(35, word(1) + word(0))
        new.assert_word(0)

    def test_guix_directory_roundtrip(self):
        tree = self.top / "tree"
        (tree / "bin").mkdir(parents=True)
        (tree / "empty").mkdir()
        payload = bytes(range(256)) * 257 + b"end"
        (tree / "bin/tool").write_bytes(payload)
        (tree / "bin/tool").chmod(0o755)
        (tree / "data").write_bytes(payload)
        (tree / "link").symlink_to("bin/tool")
        (tree / "dangling").symlink_to("missing")
        script = self.top / "add.scm"
        script.write_text("""(use-modules (guix store))
(with-store store
  (display (add-to-store store "tree" #t "sha256" (cadr (command-line)))))
""")
        guix = self.env["GUIX"]
        expected = subprocess.check_output([guix, "hash", "-S", "nar", "-f", "hex", tree],
                                           env=self.env, text=True, timeout=30).strip()
        path = store_path(self.store, "source", expected, "tree")

        def roundtrip(daemon):
            c, server = self.server(daemon)
            added = subprocess.check_output([guix, "repl", script, tree], env=self.env,
                                            text=True, timeout=30).strip()
            self.assertEqual(added, path)
            item = Path(path)
            self.assertTrue((item / "empty").is_dir())
            self.assertEqual(os.readlink(item / "link"), "bin/tool")
            self.assertEqual(os.readlink(item / "dangling"), "missing")
            self.assertEqual((item / "link").read_bytes(), payload)
            self.assertEqual((item / "data").read_bytes(), payload)
            self.assertEqual((item / "bin/tool").stat().st_mode & 0o777, 0o555)
            self.assertEqual((item / "data").stat().st_mode & 0o777, 0o444)
            c.call(4, blob(path))
            self.assertEqual(c.text(), expected)
            archive = c.call(16, blob(path) + word(0))
            c.assert_word(1)
            self.assertEqual(c.gc(3, [path]), [path])
            self.assertFalse(item.exists())
            c.close()
            self.stop(server)
            return archive

        self.assertEqual(roundtrip(REFERENCE), roundtrip(DAEMON))

    def test_builtin_git_download(self):
        directory = self.top / "git"
        directory.mkdir()
        env = dict(os.environ, GIT_CONFIG_GLOBAL="/dev/null", GIT_CONFIG_NOSYSTEM="1")

        def git(work, *args):
            return subprocess.check_output(["git", "-c", "user.name=fixture", "-c", "user.email=test@example.org",
                                            "-c", "protocol.file.allow=always", *args], cwd=work, env=env,
                                           timeout=10, text=True, stderr=subprocess.PIPE).strip()

        def repository(name):
            repo = directory / name
            repo.mkdir()
            git(repo, "init", "-q", "-b", "main")
            (repo / "tool").write_bytes(b"hello")
            (repo / "tool").chmod(0o755)
            (repo / "link").symlink_to("tool")
            git(repo, "add", ".")
            git(repo, "commit", "-q", "-m", "initial")
            return repo

        def node(path):
            if path.is_symlink():
                return b"".join(map(blob, ["(", "type", "symlink", "target", os.readlink(path), ")"]))
            if path.is_file():
                return nar(path.read_bytes(), bool(path.stat().st_mode & 0o100))[len(blob("nix-archive-1")):]
            body = b"".join(map(blob, ["(", "type", "directory"]))
            for entry in sorted(path.iterdir()):
                if entry.name != ".git":
                    body += b"".join(map(blob, ["entry", "(", "name", entry.name, "node"])) + node(entry) + blob(")")
            return body + blob(")")

        project = repository("project")
        revision = git(project, "rev-parse", "HEAD")
        git(project, "tag", "v1")
        initial = blob("nix-archive-1") + node(project)
        repository("child")
        git(project, "submodule", "add", "-q", "../child", "deps/child")
        git(project, "commit", "-q", "-am", "add module")
        nested = blob("nix-archive-1") + node(project)
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        server = subprocess.Popen(["git", "daemon", "--export-all", "--listen=127.0.0.1", f"--port={port}",
                                   f"--base-path={directory}", str(directory)], env=env)
        self.addCleanup(self.stop, server)
        url = f"git://127.0.0.1:{port}/project"
        for _ in range(100):
            self.assertIsNone(server.poll())
            try:
                git(directory, "ls-remote", url, "HEAD")
                break
            except subprocess.CalledProcessError:
                time.sleep(0.02)
        else:
            self.fail("等待本地 Git 服务超时")
        self.forbid_guix()
        self.env["PATH"] = str(self.top / "empty-bin")
        self.start()
        c = self.client()
        for name, rev, archive, recursive in (
                ("commit", revision, initial, False),
                ("tag", "v1", initial, False),
                ("recursive", "main", nested, True)):
            with self.subTest(name=name):
                drv, out = self.builtin(c, name, url, archive, commit=rev, recursive=recursive)
                c.call(9, strings([drv]) + word(0))
                c.assert_word(1)
                self.assertEqual((out / "link").read_bytes(), b"hello")
                self.assertEqual((out / "tool").stat().st_mode & 0o777, 0o555)
                self.assertFalse(list(out.rglob(".git")))
                if recursive:
                    self.assertEqual((out / "deps/child/tool").read_bytes(), b"hello")

    def test_guix_publish(self):
        guix = self.env["GUIX"]
        for key in list(self.env):
            if key.lower().endswith("_proxy"):
                self.env.pop(key)
        self.env.pop("GUIX_ALLOW_UNAUTHENTICATED_SUBSTITUTES", None)
        subprocess.run([guix, "archive", "--generate-key=(genkey (rsa (nbits 4:2048)))"],
                       env=self.env, check=True, timeout=60)
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        publish_env = self.env.copy()
        self.forbid_guix()
        self.start(f"--substitute-urls=http://127.0.0.1:{port}", substitutes=True)
        c = self.client()
        c.options()
        contents = os.urandom(1_048_579)
        path = c.add("publish", contents)
        signed = c.call(16, blob(path) + word(1))
        c.assert_word(1)
        self.assertIn(b"(sig-val", signed[len(contents):])
        publish = subprocess.Popen([guix, "publish", "--listen=127.0.0.1", f"--port={port}",
                                    "-C", "zstd", "-C", "gzip", "--workers=2"], env=publish_env)
        self.addCleanup(self.stop, publish)
        for _ in range(200):
            self.assertIsNone(publish.poll())
            try:
                with socket.create_connection(("127.0.0.1", port), timeout=1):
                    break
            except ConnectionError:
                time.sleep(0.05)
        else:
            self.fail("等待本地 Guix 发布服务超时")
        c.call(3, blob(path))
        c.assert_word(1)
        c.call(9, strings([path]) + word(1))
        c.assert_word(1)
        self.assertIn(b"/nar/zstd/", c.logs)
        self.assertIn(f"@ substituter-succeeded {path}\n".encode(), c.logs)
        self.assertEqual(Path(path).read_bytes(), contents)

    def test_signed_http_substitutes(self):
        guix = self.env["GUIX"]
        setup_signing(guix, self.config)
        self.forbid_guix()
        signer = self.top / "sign.scm"
        signer.write_text("""(use-modules (guix pki) (guix base16) (guix base64)
             (gcrypt pk-crypto) (rnrs bytevectors))
(define key (read-file-sexp %public-key-file))
(define hash (base16-string->bytevector (cadr (command-line))))
(define data (bytevector->hash-data hash #:key-type (key-type key)))
(define signature (signature-sexp data (read-file-sexp %private-key-file) key))
(display (base64-encode (string->utf8 (canonical-sexp->string signature))))
""")
        directory = self.top / "cache-server"
        directory.mkdir()
        (directory / "nix-cache-info").write_text(f"StoreDir: {self.store}\nWantMassQuery: 0\n")
        started = []
        queries = []
        active = set()
        overlap = threading.Event()
        lock = threading.Lock()
        registered = []
        database = self.top / "db/db.sqlite"

        class Cache(SimpleHTTPRequestHandler):
            def do_GET(self):
                if not self.path.endswith(".nar"):
                    queries.append(self.path)
                    return super().do_GET()
                with lock:
                    started.append(self.path)
                    active.add(self.path)
                    if {"/left.nar", "/right.nar"} <= active:
                        overlap.set()
                try:
                    if self.path in ("/left.nar", "/right.nar"):
                        overlap.wait(5)
                    if self.path == "/substituted.nar":
                        with closing(sqlite3.connect(f"file:{database}?mode=ro", uri=True)) as db:
                            registered.extend(row[0] for row in db.execute("SELECT path FROM ValidPaths"))
                    super().do_GET()
                finally:
                    with lock:
                        active.discard(self.path)

        server = ThreadingHTTPServer(("127.0.0.1", 0), partial(Cache, directory=directory))
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(thread.join, 2)
        self.addCleanup(server.shutdown)
        self.env.pop("GUIX_ALLOW_UNAUTHENTICATED_SUBSTITUTES", None)
        self.env.pop("http_proxy", None)
        offline = socket.socket()
        self.addCleanup(offline.close)
        offline.bind(("127.0.0.2", 0))
        host, port = offline.getsockname()
        urls = f"http://{host}:{port} http://127.0.0.1:{server.server_port}"
        self.start("--disable-chroot", "--substitute-urls=" + urls, substitutes=True)
        c = self.client()
        c.options([("build-max-jobs", "2")])

        def publish(name, contents, refs=(), corrupt=False, signed=True, path=None, separate=False):
            archive = nar(contents)
            if path is None:
                path = store_path(self.store, "text" + "".join(":" + ref for ref in refs), digest(contents), name)
            references = " ".join(Path(ref).name for ref in refs)
            hashed = base32(hashlib.sha256(archive).digest())
            location = f"URL: {name}.nar\nCompression: none\nFileSize: {len(archive)}\n"
            body = (f"StorePath: {path}\n{'' if separate else location}"
                    f"NarHash: sha256:{hashed}\nNarSize: {len(archive)}\nReferences: {references}\n"
                    "System: x86_64-linux\n").encode()
            if signed:
                signature = subprocess.check_output([guix, "repl", signer, digest(body)], env=self.env, timeout=15)
                body += b"Signature: 1;localhost;" + signature + b"\n"
            if separate:
                body += location.encode()
            (directory / (Path(path).name[:32] + ".narinfo")).write_bytes(body)
            (directory / (name + ".nar")).write_bytes(nar(b"bad") if corrupt else archive)
            return path

        dependency = publish("dep", b"dep")
        branches = sorted([publish(name, name.encode(), [dependency]) for name in ("left", "right")])
        output = publish("substituted", b"value", branches, separate=True)
        broken = publish("corrupt", b"ok!", corrupt=True)
        unsigned = publish("unsigned", b"unauthorized", signed=False)
        c.call(3, blob(unsigned))
        c.assert_word(0)
        extra = publish("extra", b"data", separate=True)
        metadata = directory / (Path(extra).name[:32] + ".narinfo")
        original = metadata.read_bytes()
        for changed in (original + b"References: \n", original.replace(b"NarSize: ", b"NarSize: 9"),
                        original.replace(b"URL: extra.nar", b"URL: file:///not-a-cache")):
            metadata.write_bytes(changed)
            c.call(3, blob(extra))
            c.assert_word(0)
        c.call(32, strings([output, dependency]))
        self.assertEqual(c.items(), sorted([output, dependency]))
        for minor in (6, 7, 100):
            reader = self.client(minor=minor)
            reader.call(21, blob(output))
            reader.assert_word(1)
            self.assertEqual((reader.text(), reader.items()), ("", branches))
            reader.assert_word(len(nar(b"value")))
            if minor >= 7:
                reader.assert_word(len(nar(b"value")))
            reader.call(1, blob(output))
            reader.assert_word(0)
        self.assertEqual(queries.count("/" + Path(output).name[:32] + ".narinfo"), 1)
        acl = self.config / "acl"
        trusted = acl.read_bytes()
        acl.write_bytes(b"(acl)")
        c.call(3, blob(output))
        c.assert_word(0)
        acl.write_bytes(trusted)
        with self.assertRaises(ProtocolError) as error:
            c.call(10, blob(broken))
        diagnostics = str(error.exception).encode() + c.logs
        self.assertRegex(diagnostics, rb"hash[ -]mismatch")
        self.assertFalse(Path(broken).exists())
        c.call(1, blob(broken))
        c.assert_word(0)
        other = self.client()
        other.options([("build-max-jobs", "2")])
        for client in (c, other):
            client.sock.sendall(word(10) + blob(output))
        for client in (c, other):
            client.finish()
            client.assert_word(1)
        self.assertEqual(Path(output).read_bytes(), b"value")
        self.assertEqual(Path(dependency).read_bytes(), b"dep")
        for name in ("dep", "left", "right", "substituted"):
            self.assertEqual(started.count(f"/{name}.nar"), 1)
        self.assertTrue(overlap.is_set(), "两个独立替代下载没有并行")
        self.assertEqual(set(registered), {dependency, *branches})
        c.call(5, blob(output))
        self.assertEqual(c.items(), branches)

        shell = c.upload("bash", nar(Path(shutil.which("bash")).read_bytes(), True))
        source, built = self.recipe(c, shell, "local-input", 'echo local > "$out"')
        drv, target = self.recipe(c, shell, "cached-output", "exit 42",
                                  dependencies=[(source, digest(Path(source).read_bytes()))])
        publish("cached-output", b"prebuilt", [built], path=target)
        c.call(9, strings([drv]) + word(0))
        c.assert_word(1)
        self.assertEqual(Path(built).read_text(), "local\n")
        self.assertEqual(Path(target).read_bytes(), b"prebuilt")
        self.assertEqual(started.count("/cached-output.nar"), 1)

        first, backup = {}, {}
        origins = self.http(first) + " " + self.http(backup)
        c.options([("substitute-urls", origins)])
        fallback = publish("fallback", b"from-backup", separate=True)
        info = "/" + Path(fallback).name[:32] + ".narinfo"
        original = (directory / info[1:]).read_bytes()
        first[info] = original
        backup[info] = original
        backup["/fallback.nar"] = nar(b"from-backup")
        c.call(10, blob(fallback))
        c.assert_word(1)
        self.assertEqual(Path(fallback).read_bytes(), b"from-backup")

        alternate = publish("alternate", b"equivalent", separate=True)
        info = "/" + Path(alternate).name[:32] + ".narinfo"
        original = (directory / info[1:]).read_bytes()
        first[info] = b"".join(line for line in original.splitlines(keepends=True)
                               if not line.startswith(b"Signature:"))
        first["/alternate.nar"] = nar(b"equivalent")
        backup[info] = original
        c.call(10, blob(alternate))
        c.assert_word(1)
        self.assertEqual(Path(alternate).read_bytes(), b"equivalent")

        fresh = publish("fresh", b"refresh")
        info = "/" + Path(fresh).name[:32] + ".narinfo"
        original = (directory / info[1:]).read_bytes()

        def no_cache(handler):
            handler.send_response(200)
            handler.send_header("Cache-Control", "no-store")
            handler.send_header("Content-Length", str(len(original)))
            handler.end_headers()
            handler.wfile.write(original)

        first[info] = no_cache
        c.call(3, blob(fresh))
        c.assert_word(1)
        del first[info]
        c.call(3, blob(fresh))
        c.assert_word(0)

        lookups = []

        def cacheable(handler):
            lookups.append(handler.path)
            handler.send_response(200)
            handler.send_header("Cache-Control", "public, max-age=120")
            handler.send_header("Age", "60")
            handler.send_header("Content-Length", str(len(original)))
            handler.end_headers()
            handler.wfile.write(original)

        origin = self.http({info: cacheable})
        c.options([("substitute-urls", origin)])
        for _ in range(2):
            c.call(3, blob(fresh))
            c.assert_word(1)
        self.assertEqual(lookups, [info])
        entry, = (self.top / "cache").rglob(digest((origin + info).encode()))
        cached = entry.read_bytes()
        self.assertTrue(cached.endswith(original))
        entry.write_bytes(cached.replace(b"NarSize: ", b"NarSize: 9"))
        c.call(3, blob(fresh))
        c.assert_word(1)
        self.assertEqual(lookups, [info] * 2)
        self.assertEqual(entry.read_bytes(), cached)
        expired = time.time() - 90
        os.utime(entry, (expired, expired))
        c.call(3, blob(fresh))
        c.assert_word(1)
        self.assertEqual(lookups, [info] * 3)

    def test_restart(self):
        original, server = self.server(REFERENCE)
        shell = original.upload("bash", nar(Path(shutil.which("bash")).read_bytes(), True))
        drv, expected = self.recipe(original, shell, "hello", 'echo hello > "$out"')
        original.close()
        self.stop(server)
        rewritten, server = self.server(DAEMON)
        rewritten.call(9, strings([drv]) + word(0))
        rewritten.assert_word(1)
        self.assertEqual(Path(expected).read_bytes(), b"hello\n")
        added = rewritten.add("output-ref", b"retained", [expected])
        rewritten.close()
        self.stop(server)
        restored, _ = self.server(REFERENCE)
        restored.call(5, blob(added))
        self.assertEqual(restored.items(), [expected])
        restored.call(18, blob(expected))
        self.assertEqual(restored.text(), drv)
        restored.call(35, word(1) + word(0))
        restored.assert_word(0)
        with closing(sqlite3.connect(self.top / "db/db.sqlite")) as db:
            self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])
            self.assertEqual(db.execute("PRAGMA integrity_check").fetchall(), [("ok",)])

    def test_offload_protocol(self):
        setup_signing(self.env["GUIX"], self.config)
        source, first = self.server(REFERENCE)
        shell = source.upload("bash", nar(Path(shutil.which("bash")).read_bytes(), True))
        drv, out = self.recipe(source, shell, "remote", 'echo remote > "$out"')
        source.call(9, strings([drv]) + word(0))
        source.assert_word(1)
        bundle = word(1) + source.call(16, blob(out) + word(1)) + word(0)
        source.assert_word(1)
        (self.top / "archive").write_bytes(bundle)
        source.close()
        self.stop(first)
        cleanup, second = self.server(REFERENCE)
        self.assertEqual(cleanup.gc(3, [out]), [out])
        cleanup.close()
        self.stop(second)
        helper = self.top / "agent"
        helper.write_text(f"""#!{shutil.which("bash")}
set -eu
if test "$1" != offload; then exec "$REAL_GUIX" "$@"; fi
read -r request
echo '# postpone'
read -r next
test "$request" = "$next"
echo '# accept'
read -r closure
read -r missing
printf '%s\\n' "$request" "$closure" "$missing" > "$FIXTURE/messages"
echo remote-diagnostic
echo remote-log >&4
exec "$REAL_GUIX" repl "$FIXTURE/receive.scm"
""")
        helper.chmod(0o700)
        (self.top / "receive.scm").write_text("""(use-modules (guix nar))
(call-with-input-file (string-append (getenv "FIXTURE") "/archive")
  (lambda (port) (restore-file-set port #:lock? #f)))
""")
        self.socket = str(self.top / "offload")
        self.env.update(REAL_GUIX=self.env["GUIX"], GUIX=str(helper),
                        GUIX_DAEMON_SOCKET=self.socket, FIXTURE=str(self.top))
        self.start("--max-jobs=0", "--disable-chroot", offload=True)
        c = self.client()
        c.options([("build-poll-interval", "0"), ("multiplexed-build-output", "true")],
                  substitutes=False, offload=True)
        c.call(9, strings([drv]) + word(0))
        c.assert_word(1)
        self.assertEqual(Path(out).read_bytes(), b"remote\n")
        start = next(line for line in c.logs.splitlines() if line.startswith(b"@ build-started "))
        pid = start.split()[-1]
        for message in (b"remote-log\n", b"remote-diagnostic\n"):
            self.assertIn(b"@ build-log " + pid + b" %d\n" % len(message) + message, c.logs)
        request, closure, missing = (self.top / "messages").read_text().splitlines()
        self.assertEqual(request.split(), ["0", "x86_64-linux", drv])
        self.assertEqual(set(closure.split()), {drv, shell})
        self.assertEqual(missing, out)

    def test_signed_archive(self):
        setup_signing(self.env["GUIX"], self.config)
        data = os.urandom(524293)
        original, server = self.server(REFERENCE)
        shell = original.upload("bash", nar(Path(shutil.which("bash")).read_bytes(), True))
        drv, output = self.recipe(original, shell, "signed", 'echo signed > "$out"')
        original.call(9, strings([drv]) + word(0))
        original.assert_word(1)
        payload = original.add("payload", data, [output])
        paths = [output, payload]
        for target in (DAEMON, REFERENCE):
            stream = bytearray()
            for path in paths:
                stream.extend(word(1))
                stream.extend(original.call(16, blob(path) + word(1)))
                original.assert_word(1)
            stream.extend(word(0))
            original.close()
            self.stop(server)
            original, server = self.server(target)
            self.assertEqual(set(original.gc(3, paths)), set(paths))
            original.call(27, source=bytes(stream))
            self.assertEqual(original.items(), paths)
            self.assertEqual(Path(output).read_bytes(), b"signed\n")
            self.assertEqual(Path(payload).read_bytes(), data)
            original.call(18, blob(output))
            self.assertEqual(original.text(), drv)
            original.call(5, blob(payload))
            self.assertEqual(original.items(), [output])


if __name__ == "__main__":
    unittest.main(verbosity=2)
