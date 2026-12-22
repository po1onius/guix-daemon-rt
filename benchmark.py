from pathlib import Path
from statistics import median
import hashlib
import sys
import time

from tests import DAEMON, DaemonBase, blob, digest, store_path, word

REFERENCE = Path(sys.argv.pop(1)).resolve()
SIZE_MIB = int(sys.argv.pop(1)) if len(sys.argv) > 1 else 64
BLOCK = bytes(range(256)) * 4096


def header(executable):
    fields = ["nix-archive-1", "(", "type", "regular"]
    if executable:
        fields.extend(["executable", ""])
    return b"".join(map(blob, [*fields, "contents"])) + word(len(BLOCK) * SIZE_MIB)


def expected(recursive):
    archive = hashlib.sha256(header(recursive))
    data = hashlib.sha256()
    for _ in range(SIZE_MIB):
        data.update(BLOCK)
        archive.update(BLOCK)
    archive.update(blob(")"))
    if recursive:
        return archive.hexdigest(), "source", archive.hexdigest()
    key = digest(f"fixed:out:sha256:{data.hexdigest()}:".encode())
    return archive.hexdigest(), "output:out", key


def sample(daemon, recursive, deduplicate, check):
    fixture = DaemonBase()
    fixture.setUp()
    try:
        fixture.store.mkdir()
        flags = [] if deduplicate else ["--disable-deduplication"]
        process = fixture.start("--disable-chroot", *flags, executable=daemon)
        client = fixture.client()
        pid, = Path(f"/proc/{process.pid}/task/{process.pid}/children").read_text().split()
        size = len(BLOCK) * SIZE_MIB
        request = word(7) + blob("payload") + word(1) + word(recursive) + blob("sha256") + header(True)
        started = time.monotonic_ns()
        client.sock.sendall(request)
        for _ in range(SIZE_MIB):
            client.sock.sendall(BLOCK)
        client.sock.sendall(blob(")"))
        client.finish()
        path = Path(client.text())
        elapsed = time.monotonic_ns() - started
        fixture.assertEqual(path.stat().st_size, size)
        fixture.assertEqual(path.stat().st_mode & 0o777, 0o555 if recursive else 0o444)
        fixture.assertEqual(path.stat().st_nlink, 2 if deduplicate else 1)
        status = Path(f"/proc/{pid}/status").read_text().splitlines()
        peak = int(next(line for line in status if line.startswith("VmHWM:")).split()[1])
        archive, kind, key = check
        fixture.assertEqual(str(path), store_path(fixture.store, kind, key, "payload"))
        client.call(4, blob(str(path)))
        fixture.assertEqual(client.text(), archive)
        with path.open("rb") as stream:
            for _ in range(SIZE_MIB):
                fixture.assertTrue(stream.read(len(BLOCK)) == BLOCK, "上传内容不符")
        return elapsed / 1e6, peak / 1024
    finally:
        fixture.doCleanups()


def compare(deduplicate):
    mode = "启用去重" if deduplicate else "关闭去重"
    for recursive, kind in ((False, "平面"), (True, "递归")):
        check = expected(recursive)
        programs = [("原版", REFERENCE), ("Rattle", DAEMON)]
        results = {name: [] for name, _ in programs}
        for _ in range(5):
            for name, daemon in programs:
                results[name].append(sample(daemon, recursive, deduplicate, check))
            programs.reverse()
        for name, measurements in results.items():
            elapsed, peak = map(median, zip(*measurements))
            print(f"{name} {mode}，{kind}上传 {SIZE_MIB} MiB，5 次中位数 {elapsed:.1f} ms，会话峰值内存 {peak:.2f} MiB")


if __name__ == "__main__":
    if not 0 < SIZE_MIB < 2**44:
        raise SystemExit("文件大小需为正整数 MiB 且能用 64 位字节数表示")
    compare(True)
    compare(False)
