"""Start the bundled evaluator using DSH Desktop's Python and local wheels."""
import hashlib
import ctypes
from contextlib import contextmanager
import multiprocessing
import os
from pathlib import Path
import socket
import subprocess
import sys
import time
from tempfile import TemporaryDirectory
from threading import Thread

BACKEND = Path(__file__).resolve().parent


def prepare_packages():
    if sys.version_info[:2] != (3, 12):
        raise RuntimeError("此插件的 Windows 依赖需要 DSH Desktop 自带的 Python 3.12。")
    wheels = sorted((BACKEND.parent / "wheels").glob("*.whl"))
    if not wheels:
        raise RuntimeError("插件缺少离线依赖，请重新安装完整的 GitHub 插件包。")
    digest = hashlib.sha256()
    for wheel in wheels:
        digest.update(wheel.name.encode())
        digest.update(wheel.read_bytes())
    cache = Path(os.environ["FUND_EVAL_DATA"]).parent / "python-packages"
    cache.mkdir(parents=True, exist_ok=True)
    dest = cache / digest.hexdigest()[:24]
    if not dest.is_dir():
        with TemporaryDirectory(dir=cache) as stage:
            pending = Path(stage) / "packages"
            subprocess.run([sys.executable, "-I", "-B", "-m", "pip", "--isolated",
                            "install", "--no-input", "--no-index", "--no-deps", "--no-compile",
                            "--disable-pip-version-check", "--target", str(pending),
                            *map(str, wheels)], check=True, stdout=sys.stderr)
            try:
                pending.rename(dest)
            except OSError:
                if not dest.is_dir():
                    raise
    sys.path[:0] = [str(BACKEND), str(dest)]


@contextmanager
def own_data_directory():
    # Each DSH host has its own account bridge. A shared queue must have one host.
    import msvcrt
    data = Path(os.environ["FUND_EVAL_DATA"])
    data.mkdir(parents=True, exist_ok=True)
    with (data / "host.lock").open("a+b") as lock:
        lock.seek(0)
        try:
            msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        except PermissionError as exc:
            raise RuntimeError("另一个 DSH 实例正在使用此评测数据目录。请在原实例中打开工作台，或先关闭该实例。") from exc
        yield


def main():
    prepare_packages()
    import uvicorn
    from eval_app import app

    with own_data_directory(), socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        server = uvicorn.Server(uvicorn.Config(app, access_log=False, log_level="warning"))

        def stop_on_disconnect():
            # A blocking read on a Windows pipe can stall a spawned Python
            # worker while it initializes its inherited standard handles.
            import msvcrt
            handle = ctypes.c_void_p(msvcrt.get_osfhandle(sys.stdin.fileno()))
            peek = ctypes.windll.kernel32.PeekNamedPipe
            while peek(handle, None, 0, None, None, None):
                time.sleep(0.25)
            server.should_exit = True

        Thread(target=stop_on_disconnect, daemon=True).start()
        print(f"PORT {sock.getsockname()[1]}", flush=True)
        server.run(sockets=[sock])


if __name__ == "__main__":
    multiprocessing.freeze_support()
    main()
