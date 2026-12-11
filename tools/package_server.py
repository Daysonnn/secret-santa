"""Export a runtime-only ZIP from a tagged commit; never read the live data tree."""
import argparse
from pathlib import Path
import subprocess
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

ROOT = Path(__file__).resolve().parents[1]
RUNTIME = (
    "santa_bot/__init__.py", "santa_bot/__main__.py", "santa_bot/app.py",
    "santa_bot/backup.py", "santa_bot/cards.py", "santa_bot/dispatch.py", "santa_bot/draw.py",
    "santa_bot/settings.py", "santa_bot/store.py", "santa_bot/telegram.py",
    "santa_bot/art/invite.jpg", "santa_bot/art/letter.jpg",
    "santa_bot/art/plan.jpg", "santa_bot/art/wish.jpg",
)


def git(*args: str) -> bytes:
    return subprocess.check_output(["git", *args], cwd=ROOT)


def main() -> None:
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("tag")
    cli.add_argument("zip", type=Path)
    opt = cli.parse_args()
    revision = git("rev-parse", "--verify", "--end-of-options", "refs/tags/" + opt.tag + "^{commit}").decode().strip()
    materials = {name: git("show", f"{revision}:{name}") for name in RUNTIME}
    materials["DEPLOY-LINUX.md"] = git("show", f"{revision}:docs/DEPLOY-LINUX.md")
    for name in ("Dockerfile", "compose.yaml", ".env.example", ".dockerignore", "CHANGELOG.md"):
        materials[name] = git("show", f"{revision}:{name}")
    materials["REVISION.txt"] = f"{opt.tag} {revision}\n".encode()
    with ZipFile(opt.zip, "x") as archive:
        for name, content in materials.items():
            entry = ZipInfo(name)
            entry.create_system = 3
            entry.external_attr = 0o100644 << 16
            archive.writestr(entry, content, compress_type=ZIP_DEFLATED, compresslevel=9)
    with ZipFile(opt.zip) as archive:
        assert archive.testzip() is None and set(archive.namelist()) == set(materials)
        assert all(archive.read(name) == content for name, content in materials.items())
        print(f"{opt.zip.name}: {opt.zip.stat().st_size} B archive; "
              f"{sum(x.file_size for x in archive.infolist())} B extracted")


if __name__ == "__main__":
    main()
