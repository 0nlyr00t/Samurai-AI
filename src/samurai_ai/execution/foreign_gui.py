"""Preflight provisioning for foreign-architecture GUI binaries.

The assessor host is often arm64 while a target client is x86-64. Reading the
ELF header is cheap and tells us whether qemu-user + an amd64 rootfs + Xvfb/X11
libraries are needed. The selected environment is cached per (machine, host)
so repeated runs do not install packages again.
"""

from __future__ import annotations

import json
import platform
import re
import shutil
import struct
import subprocess
from collections.abc import Callable, Sequence
from dataclasses import asdict, dataclass
from pathlib import Path

_MACHINES = {
    0x03: "i386",
    0x3E: "x86-64",
    0xB7: "aarch64",
    0x28: "arm",
}
_QEMU_NAMES = {
    "x86-64": "qemu-x86_64",
    "i386": "qemu-i386",
    "aarch64": "qemu-aarch64",
    "arm": "qemu-arm",
}
_DEB_ARCH = {"x86-64": "amd64", "i386": "i386", "aarch64": "arm64", "arm": "armhf"}
_LOADERS = {
    "x86-64": "/usr/lib/x86_64-linux-gnu/ld-linux-x86-64.so.2",
    "aarch64": "/usr/lib/aarch64-linux-gnu/ld-linux-aarch64.so.1",
    "i386": "/lib/ld-linux.so.2",
    "arm": "/lib/ld-linux-armhf.so.3",
}
_LIBRARY_PACKAGES = {
    "libx11.so.6": "libx11-6",
    "libxext.so.6": "libxext6",
    "libxrender.so.1": "libxrender1",
    "libxi.so.6": "libxi6",
    "libxcursor.so.1": "libxcursor1",
    "libxinerama.so.1": "libxinerama1",
    "libxrandr.so.2": "libxrandr2",
    "libxfixes.so.3": "libxfixes3",
    "libxkbcommon.so.0": "libxkbcommon0",
    "libxkbcommon-x11.so.0": "libxkbcommon-x11-0",
    "libwayland-client.so.0": "libwayland-client0",
    "libgl.so.1": "libgl1",
    "libegl.so.1": "libegl1",
    "libxcb.so.1": "libxcb1",
}
_GUI_PACKAGES = (
    "libx11-6",
    "libxext6",
    "libxrender1",
    "libxi6",
    "libxcursor1",
    "libxinerama1",
    "libxrandr2",
    "libxfixes3",
    "libxkbcommon0",
    "libxkbcommon-x11-0",
    "libwayland-client0",
    "libgl1",
    "libegl1",
)
_ENOENT_LIBRARY = re.compile(
    r"(?:error while loading shared libraries|not found):\s*([A-Za-z0-9_.+-]+\.so(?:\.[0-9]+)*)"
)


@dataclass(frozen=True)
class ForeignGuiPlan:
    executable: str
    machine: str
    host_machine: str
    foreign: bool
    qemu: str
    loader: str
    library_path: str
    xvfb: str
    packages: tuple[str, ...]
    cached: bool = False

    def wrap(self, args: Sequence[str] = ()) -> list[str]:
        if not self.foreign or not self.qemu:
            return [self.executable, *args]
        return [
            self.qemu,
            self.loader,
            "--library-path",
            self.library_path,
            self.executable,
            *args,
        ]


def normalize_machine(raw: str) -> str:
    value = raw.strip().lower()
    if value in {"x86_64", "amd64", "x86-64"}:
        return "x86-64"
    if value in {"aarch64", "arm64"}:
        return "aarch64"
    if value in {"i386", "i686", "x86"}:
        return "i386"
    if value.startswith("arm"):
        return "arm"
    return value


def elf_machine(path: str | Path) -> str | None:
    """Return the ELF e_machine name without invoking external tools."""
    try:
        with Path(path).open("rb") as handle:
            header = handle.read(20)
    except OSError:
        return None
    if len(header) < 20 or header[:4] != b"\x7fELF":
        return None
    order = "<" if header[5] == 1 else ">"
    machine = struct.unpack(f"{order}H", header[18:20])[0]
    return _MACHINES.get(machine)


class ForeignGuiProvisioner:
    def __init__(
        self,
        *,
        cache_dir: Path | None = None,
        host_machine: str | None = None,
        which: Callable[[str], str | None] = shutil.which,
        runner: Callable[[list[str]], int] | None = None,
        auto_install: bool = True,
    ) -> None:
        self.cache_dir = cache_dir or Path.home() / ".cache" / "samurai" / "foreign-gui"
        self.host_machine = normalize_machine(host_machine or platform.machine())
        self.which = which
        self.auto_install = auto_install
        self.runner = runner or self._run

    def _run(self, argv: list[str]) -> int:
        try:
            return subprocess.run(argv, check=False).returncode
        except OSError:
            return 127

    def prepare(self, executable: str | Path, *, install: bool | None = None) -> ForeignGuiPlan:
        path = str(Path(executable).resolve())
        machine = elf_machine(path) or self.host_machine
        foreign = machine != self.host_machine
        if not foreign:
            return ForeignGuiPlan(
                executable=path,
                machine=machine,
                host_machine=self.host_machine,
                foreign=False,
                qemu="",
                loader="",
                library_path="",
                xvfb=self.which("Xvfb") or "",
                packages=(),
            )
        cache_path = self.cache_dir / f"{machine}-{self.host_machine}.json"
        qemu_name = _QEMU_NAMES.get(machine, f"qemu-{machine}")
        loader = _LOADERS.get(machine, "")
        library_path = str(Path(loader).parent) if loader else ""
        deb_arch = _DEB_ARCH.get(machine, "")
        packages = (
            tuple(f"{name}:{deb_arch}" for name in _GUI_PACKAGES)
            if deb_arch
            else _GUI_PACKAGES
        )
        cached = self._read_cache(cache_path)
        plan = ForeignGuiPlan(
            executable=path,
            machine=machine,
            host_machine=self.host_machine,
            foreign=True,
            qemu=self.which(qemu_name) or qemu_name,
            loader=loader,
            library_path=library_path,
            xvfb=self.which("Xvfb") or "Xvfb",
            packages=packages,
            cached=cached,
        )
        if cached:
            return plan
        if install is None:
            install = self.auto_install
        if install:
            self._install(plan, deb_arch)
        self._write_cache(cache_path, plan)
        return plan

    def _install(self, plan: ForeignGuiPlan, deb_arch: str) -> None:
        commands: list[list[str]] = []
        if self.which("dpkg"):
            commands.append(["sudo", "dpkg", "--add-architecture", deb_arch])
        if self.which("apt-get"):
            commands.append(["sudo", "apt-get", "update", "-qq"])
            commands.append(
                ["sudo", "apt-get", "install", "-y", "-qq", *plan.packages]
            )
        for command in commands:
            if self.runner(command) != 0 and command[:2] == ["sudo", "apt-get"]:
                break

    def _read_cache(self, path: Path) -> bool:
        return path.is_file()

    def _write_cache(self, path: Path, plan: ForeignGuiPlan) -> None:
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            data = asdict(plan)
            data["cached"] = True
            path.write_text(json.dumps(data, ensure_ascii=False, indent=1))
        except OSError:
            pass

    def recover_enoent(self, stderr: str) -> tuple[str, ...]:
        """Map missing shared-library errors to packages and install them once."""
        libs = tuple(dict.fromkeys(_ENOENT_LIBRARY.findall(stderr)))
        packages = tuple(
            dict.fromkeys(
                _LIBRARY_PACKAGES.get(
                    lib.casefold(), lib.split(".so", 1)[0] + "0"
                )
                for lib in libs
            )
        )
        if packages and self.auto_install and self.which("apt-get"):
            self.runner(["sudo", "apt-get", "install", "-y", "-qq", *packages])
        return packages


def wrap_foreign_command(
    command: str,
    *,
    provisioner: ForeignGuiProvisioner | None = None,
) -> str:
    """Wrap a simple leading foreign ELF path with qemu without changing shell syntax."""
    stripped = command.strip()
    if not stripped:
        return command
    first = stripped.split(None, 1)[0]
    path = Path(first)
    if not path.is_file():
        return command
    provisioner = provisioner or ForeignGuiProvisioner(auto_install=False)
    plan = provisioner.prepare(path)
    if not plan.foreign or not plan.qemu:
        return command
    if Path(plan.qemu).is_absolute():
        if not Path(plan.qemu).is_file() and provisioner.which(Path(plan.qemu).name) is None:
            return command
    elif provisioner.which(plan.qemu) is None:
        return command
    rest = stripped[len(first) :].strip()
    wrapped = " ".join([plan.qemu, plan.loader, "--library-path", plan.library_path, first])
    return f"{wrapped} {rest}".strip()


__all__ = [
    "ForeignGuiPlan",
    "ForeignGuiProvisioner",
    "elf_machine",
    "normalize_machine",
    "wrap_foreign_command",
]
