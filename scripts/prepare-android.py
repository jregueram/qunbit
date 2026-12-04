"""Install pinned Android build tools privately under .tools; no system configuration."""

from concurrent.futures import ThreadPoolExecutor
from hashlib import file_digest
from pathlib import Path
import subprocess
from zipfile import ZipFile

ROOT = Path(__file__).resolve().parents[1] / ".tools" / "android"
GOOGLE = "https://dl.google.com/android/repository/"
PACKAGES = (
    (
        "usb",
        GOOGLE + "platform-tools_r37.0.3-win.zip",
        "89d108360a3bf2924d3bea837239edaccc22fd6ff5befd3787c4348a9fe4f09d",
    ),
    (
        "sdk",
        GOOGLE + "platform-35_r02.zip",
        "0988cacad01b38a18a47bac14a0695f246bc76c1b06c0eeb8eb0dc825ab0c8e0",
    ),
    (
        "build",
        GOOGLE + "build-tools_r35_windows.zip",
        "5753c679a1b90bcf6fbc9945a2ce39dfb9e74f1df0831a1e1866ae5b594326f0",
    ),
    (
        "jdk",
        "https://github.com/adoptium/temurin17-binaries/releases/download/jdk-17.0.21.1%2B2/OpenJDK17U-jdk_x64_windows_hotspot_17.0.21.1_2.zip",
        "eafba0944f777abdc74d5aad16049c9b5a1275b6ce99e2939ba9f7f3e6f08c87",
    ),
)


def install(item):
    name, url, expected = item
    archive = ROOT / (name + ".zip")

    def valid():
        if not archive.is_file():
            return False
        with archive.open("rb") as stream:
            return file_digest(stream, "sha256").hexdigest() == expected

    if not valid():
        subprocess.run(
            [
                "curl.exe",
                "--fail",
                "--location",
                "--silent",
                "--show-error",
                "--retry",
                "2",
                "--max-time",
                "600",
                "--output",
                str(archive),
                url,
            ],
            check=True,
        )
    if not valid():
        raise ValueError(f"Checksum mismatch: {name}")
    with ZipFile(archive) as source:
        source.extractall(ROOT / name)
    print(f"{name} verified", flush=True)


if __name__ == "__main__":
    ROOT.mkdir(parents=True, exist_ok=True)
    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(install, PACKAGES))
