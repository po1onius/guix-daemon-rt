import os
from pathlib import Path
import shlex
import shutil
import subprocess
import tempfile


def setup_signing(guix, *configs):
    with tempfile.TemporaryDirectory(prefix="guix-test-keys-") as temporary:
        root = Path(temporary)
        store = root / "store"
        store.mkdir()
        env = dict(os.environ, NIX_STORE_DIR=str(store),
                   GUIX_CONFIGURATION_DIRECTORY=temporary,
                   GUIX_DAEMON_SOCKET=str(root / "socket"),
                   GUIX_STATE_DIRECTORY=str(root / "state"))
        subprocess.run([guix, "archive", "--generate-key"], env=env, check=True, timeout=60)
        for config in configs:
            for name in ("signing-key.pub", "signing-key.sec"):
                target = config / name
                shutil.copyfile(root / name, target)
                target.chmod(0o400)


def static_program(variable, package, binary):
    if os.environ.get(variable):
        paths = [Path(os.environ[variable])]
    else:
        print(f"正在从 {package} 的输出中查找 {binary}", flush=True)
        command = shlex.split(os.getenv("GUIX_BUILD", "guix build"))
        outputs = subprocess.check_output([*command, package], text=True)
        paths = [Path(directory) / "bin" / binary for directory in outputs.splitlines()]
    candidates = [path for path in paths if path.is_file() and os.access(path, os.X_OK)]
    if len(candidates) != 1:
        raise SystemExit(f"无法确定 {binary} 所在的唯一输出，请设置 {variable}")
    return str(candidates[0].resolve())
