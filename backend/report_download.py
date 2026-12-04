"""Save an explicitly requested report to the Windows Downloads known folder."""
import os
from pathlib import Path
from tempfile import NamedTemporaryFile
import winreg


def downloads_folder():
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                            r"Software\Microsoft\Windows\CurrentVersion\Explorer\User Shell Folders") as key:
            location, _ = winreg.QueryValueEx(key, "{374DE290-123F-4565-9164-39C4925E467B}")
        return Path(os.path.expandvars(location))
    except FileNotFoundError:
        return Path.home() / "Downloads"


def save_report(filename, contents):
    folder = downloads_folder()
    folder.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=folder, suffix=".tmp", delete=False) as temporary:
        staged = Path(temporary.name)
    try:
        staged.write_bytes(contents)
        target = folder / filename
        counter = 1
        while True:
            try:
                # Windows rename is atomic and fails if another download already owns this name.
                staged.rename(target)
                return target
            except FileExistsError:
                counter += 1
                target = folder / f"{Path(filename).stem} ({counter}).docx"
    finally:
        staged.unlink(missing_ok=True)
