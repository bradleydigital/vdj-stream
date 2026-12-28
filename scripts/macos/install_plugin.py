"""Install only our bundle; preserve existing copies as timestamped backups."""
import os
from pathlib import Path
import shutil
import subprocess
import time

ROOT = Path(__file__).resolve().parents[2]
BUNDLE = "VDJ Companion Source.bundle"


def destinations(home: Path, override: str | None = None) -> list[Path]:
    if override:
        target = Path(override).expanduser().resolve()
        if not target.is_dir():
            raise RuntimeError("VDJ_PLUGIN_DIR must be an existing OnlineSources folder.")
        return [target]
    configured = os.environ.get("VDJ_HOME")
    homes = [Path(configured).expanduser()] if configured else [
        home / "Library/Application Support/VirtualDJ", home / "Documents/VirtualDJ"]
    homes = [path for path in homes if path.is_dir()]
    if len(homes) != 1:
        raise RuntimeError("Open VirtualDJ once, then close it. If multiple/custom folders exist, set VDJ_HOME (see docs/MACOS.md).")
    # Install the universal binary for every architecture already used by VirtualDJ.
    folders = [homes[0] / name / "OnlineSources"
               for name in ("PluginsMacArm", "PluginsArm", "Plugins64", "PluginsMac")
               if (homes[0] / name).is_dir()]
    if not folders:
        raise RuntimeError("No known VirtualDJ plugin folder found. Set VDJ_PLUGIN_DIR explicitly; see docs/MACOS.md.")
    return folders


def plugin_bundle(root: Path) -> Path:
    plugin = root / "plugin/online-source"
    build = root / "scripts/macos/build-plugin.sh"
    if not build.is_file():
        # Release ZIPs ship a signed bundle and need no compiler.
        bundle = plugin / "prebuilt/macos" / BUNDLE
        if not bundle.is_dir():
            raise RuntimeError("Missing macOS plugin. Extract the complete macOS ZIP and retry.")
        return bundle

    bundle = plugin / "build/macos" / BUNDLE
    binary = bundle / "Contents/MacOS/VDJCompanionSource"
    inputs = [build, root / "MACOS_VERSION", *plugin.glob("src/*.*"),
              *plugin.glob("platform/macos/*.cpp"), *plugin.parent.glob("sdk/*.h")]
    if not binary.is_file() or any(path.stat().st_mtime_ns > binary.stat().st_mtime_ns for path in inputs):
        if subprocess.run(["xcode-select", "-p"], capture_output=True).returncode:
            raise RuntimeError("Run xcode-select --install in Terminal, finish installation, then reopen START.command.")
        print("Building the universal VirtualDJ plugin…", flush=True)
        subprocess.run(["bash", str(build)], cwd=root, check=True)
    return bundle


def install() -> None:
    source = plugin_bundle(ROOT)
    subprocess.run(["codesign", "--verify", "--strict", str(source)], check=True)
    for directory in destinations(Path.home(), os.environ.get("VDJ_PLUGIN_DIR")):
        directory.mkdir(parents=True, exist_ok=True)
        target = directory / BUNDLE
        executable = Path("Contents/MacOS/VDJCompanionSource")
        if (target / executable).is_file() and (target / executable).read_bytes() == (source / executable).read_bytes():
            print(f"Plugin already installed: {target}")
            continue
        if subprocess.run(["pgrep", "-ix", "VirtualDJ"], capture_output=True).returncode == 0:
            raise RuntimeError("Close VirtualDJ before installing the plugin.")
        staged = directory / f".{BUNDLE}.{os.getpid()}.tmp"
        shutil.copytree(source, staged)
        backup = None
        try:
            if target.exists():
                backup = directory / f"{BUNDLE}.backup-{time.time_ns()}"
                target.rename(backup)
            staged.rename(target)
        except Exception:
            if backup and not target.exists():
                backup.rename(target)
            raise
        finally:
            if staged.exists():
                shutil.rmtree(staged)
        print(f"Installed: {target}")


if __name__ == "__main__":
    try:
        install()
    except (RuntimeError, OSError, subprocess.CalledProcessError) as exc:
        raise SystemExit(str(exc)) from exc
