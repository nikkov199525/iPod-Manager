"""Install the Windows x64 libimobiledevice runtime beside the application."""

import hashlib
import io
from pathlib import Path
from urllib.request import urlopen
from zipfile import ZipFile

URL = ("https://github.com/jrjr/libimobiledevice-windows/releases/download/"
       "v20261220-74585f8/libimobile-suite-latest_w64.zip")
SHA256 = "ba8f9c388fbb8b1d7f1d6d59e87a9c6b87e23aaa91baca7a7a3ee5fc17b43587"


def install():
    folder = Path(__file__).resolve().parent / "bin" / "ios"
    with urlopen(URL, timeout=60) as response:
        data = response.read()
    if hashlib.sha256(data).hexdigest() != SHA256:
        raise RuntimeError("libimobiledevice: SHA256 mismatch")
    folder.mkdir(parents=True, exist_ok=True)
    with ZipFile(io.BytesIO(data)) as archive:
        for name in archive.namelist():
            if name.endswith(".dll") and Path(name).name == name:
                (folder / name).write_bytes(archive.read(name))


if __name__ == "__main__":
    install()
