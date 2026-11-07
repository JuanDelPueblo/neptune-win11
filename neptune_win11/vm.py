from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import signal
import socket
import subprocess
import time

from .media import GUEST_TOOLS_ISO, GUEST_TOOLS_SHA256, TEMPLATE_ROOT, sha256
from .state import InstallState


PREFIX = Path("/opt/neptune")
GRAPHICS_ISO = PREFIX / "graphics.iso"
QEMU = PREFIX / "bin/qemu-system-x86_64"
QEMU_IMG = PREFIX / "bin/qemu-img"
OVMF_CODE = Path("/usr/share/edk2/x64/OVMF_CODE.secboot.4m.fd")
OVMF_VARS_TEMPLATE = Path("/usr/share/edk2/x64/OVMF_VARS.4m.fd")


def format_elapsed(seconds: float) -> str:
    total = max(0, int(seconds))
    hours, remainder = divmod(total, 3600)
    minutes, seconds = divmod(remainder, 60)
    return f"{hours:02d}:{minutes:02d}:{seconds:02d}"


def wait_for_socket(path: Path, process: subprocess.Popen[bytes], timeout: float = 20) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if path.exists():
            return
        if process.poll() is not None:
            raise RuntimeError(f"process exited before creating {path}")
        time.sleep(0.1)
    raise TimeoutError(f"timed out waiting for {path}")


def qmp(path: Path, command: dict[str, object]) -> dict[str, object]:
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
        connection.settimeout(5)
        connection.connect(str(path))
        stream = connection.makefile("rwb", buffering=0)
        json.loads(stream.readline())
        stream.write(b'{"execute":"qmp_capabilities"}\n')
        json.loads(stream.readline())
        stream.write(json.dumps(command).encode() + b"\n")
        while True:
            response = json.loads(stream.readline())
            if "return" in response or "error" in response:
                return response


def prepare_vm_files(state_root: Path) -> dict[str, Path]:
    vm = state_root / "vm"
    logs = state_root / "logs"
    vm.mkdir(parents=True, exist_ok=True)
    logs.mkdir(parents=True, exist_ok=True)
    paths = {
        "vm": vm,
        "logs": logs,
        "disk": vm / "windows.qcow2",
        "vars": vm / "OVMF_VARS.4m.fd",
        "tpm": vm / "tpm",
        "tpm_socket": vm / "swtpm.sock",
        "qmp": vm / "qmp.sock",
        "spice": vm / "spice.sock",
        "qemu_log": logs / "qemu.log",
        "swtpm_log": logs / "swtpm.log",
        "screenshot": logs / "install-progress.ppm",
    }
    paths["tpm"].mkdir(exist_ok=True)
    if not paths["disk"].exists():
        subprocess.run(
            [str(QEMU_IMG), "create", "-f", "qcow2", str(paths["disk"]), "128G"],
            check=True,
        )
    if not paths["vars"].exists():
        shutil.copy2(OVMF_VARS_TEMPLATE, paths["vars"])
    return paths


def start_tpm(paths: dict[str, Path]) -> tuple[subprocess.Popen[bytes], object]:
    paths["tpm_socket"].unlink(missing_ok=True)
    log = paths["swtpm_log"].open("wb")
    process = subprocess.Popen([
        "swtpm", "socket", "--tpm2",
        "--tpmstate", f"dir={paths['tpm']}",
        "--ctrl", f"type=unixio,path={paths['tpm_socket']},terminate",
        "--flags", "not-need-init,startup-clear",
    ], stdout=log, stderr=subprocess.STDOUT)
    wait_for_socket(paths["tpm_socket"], process)
    return process, log


def common_qemu(paths: dict[str, Path]) -> list[str]:
    return [
        str(QEMU), "-name", "neptune-win11",
        "-machine", "q35,accel=kvm", "-enable-kvm", "-cpu", "host",
        "-smp", os.environ.get("NEPTUNE_CPUS", "8"),
        "-m", os.environ.get("NEPTUNE_RAM", "8G"),
        "-drive", f"if=pflash,format=raw,readonly=on,file={OVMF_CODE}",
        "-drive", f"if=pflash,format=raw,file={paths['vars']}",
        "-chardev", f"socket,id=chrtpm,path={paths['tpm_socket']}",
        "-tpmdev", "emulator,id=tpm0,chardev=chrtpm",
        "-device", "tpm-tis,tpmdev=tpm0",
        "-drive", f"if=none,id=osdisk,format=qcow2,file={paths['disk']},discard=unmap",
        "-device", "nvme,drive=osdisk,serial=NEPTUNEWIN11",
        "-device", "qemu-xhci,id=xhci", "-device", "usb-kbd,bus=xhci.0",
        "-device", "usb-tablet,bus=xhci.0",
        "-device", "e1000e,netdev=net0", "-netdev", "user,id=net0",
        "-monitor", "none", "-qmp", f"unix:{paths['qmp']},server=on,wait=off",
    ]


def run_qemu(arguments: list[str], paths: dict[str, Path]) -> tuple[subprocess.Popen[bytes], object]:
    for key in ("qmp", "spice"):
        paths[key].unlink(missing_ok=True)
    log = paths["qemu_log"].open("wb")
    process = subprocess.Popen(arguments, stdout=log, stderr=subprocess.STDOUT)
    wait_for_socket(paths["qmp"], process)
    return process, log


def stop_process(process: subprocess.Popen[bytes] | None) -> None:
    if process is None or process.poll() is not None:
        return
    process.terminate()
    try:
        process.wait(timeout=15)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait()


def read_seed_file(seed: Path, name: str) -> bytes | None:
    result = subprocess.run(["mtype", "-i", str(seed), f"::/{name}"], capture_output=True)
    return result.stdout if result.returncode == 0 else None


def validate_seed(seed: Path) -> None:
    # A seed prepared by an older image can report success without installing
    # the bundled graphics drivers. A reused seed may contain old markers.
    if read_seed_file(seed, "setup.ps1") != (TEMPLATE_ROOT / "setup.ps1").read_bytes():
        raise ValueError("stale unattended setup script. Run prepare again with this image.")
    if any(read_seed_file(seed, name) is not None for name in ("complete.txt", "failed.txt")):
        raise ValueError("used unattended media. Run prepare again with this image.")


def installation_result(seed: Path) -> str:
    failure = read_seed_file(seed, "failed.txt")
    if failure is not None:
        message = failure.decode("utf-8-sig", errors="replace").strip()
        raise RuntimeError(f"Windows guest setup failed: {message}")
    marker = read_seed_file(seed, "complete.txt")
    if not marker or not marker.startswith(b"Completed: "):
        raise RuntimeError("Windows powered off without the guest completion marker")
    return marker.decode().strip()


def install_windows(iso: Path, state_root: Path, state_file: Path) -> int:
    state = InstallState.load(state_file)
    if state.phase not in {"media-ready", "install-failed"}:
        raise ValueError(f"installation requires media-ready state, found {state.phase}")
    iso = iso.resolve()
    media = state_root / "media"
    seed = media / "unattend.img"
    guest_tools = media / GUEST_TOOLS_ISO
    for required in (iso, seed):
        if not required.is_file():
            raise ValueError(f"required installation media is missing: {required}")

    if not guest_tools.is_file() or sha256(guest_tools) != GUEST_TOOLS_SHA256:
        raise ValueError(
            f"missing or invalid {GUEST_TOOLS_ISO}. Run prepare again with this image."
        )

    if not GRAPHICS_ISO.is_file():
        raise ValueError("missing guest graphics disc. Rebuild the container image.")
    validate_seed(seed)

    paths = prepare_vm_files(state_root)
    state.phase = "installing"
    state.detail = "Windows Setup is running"
    state.save(state_file)
    tpm_process: subprocess.Popen[bytes] | None = None
    qemu_process: subprocess.Popen[bytes] | None = None
    tpm_log = qemu_log = None
    try:
        tpm_process, tpm_log = start_tpm(paths)
        arguments = common_qemu(paths) + [
            "-drive", f"if=none,id=windows-media,format=raw,readonly=on,file={iso}",
            "-device", "ide-cd,bus=ide.0,drive=windows-media,bootindex=1",
            "-drive", f"if=none,id=guest-tools,format=raw,readonly=on,file={guest_tools}",
            "-device", "ide-cd,bus=ide.1,drive=guest-tools",
            "-drive", f"if=none,id=graphics,format=raw,readonly=on,file={GRAPHICS_ISO}",
            "-device", "ide-cd,bus=ide.2,drive=graphics",
            "-drive", f"if=floppy,format=raw,file={seed}",
            "-device", "virtio-vga",
            "-spice", f"unix=on,addr={paths['spice']},gl=off,disable-ticketing=on",
            "-display", "none",
        ]
        qemu_process, qemu_log = run_qemu(arguments, paths)
        started = time.monotonic()
        print(f"Windows installation started; QEMU log: {paths['qemu_log']}", flush=True)
        print(
            f"Progress snapshots will be reported every "
            f"{os.environ.get('NEPTUNE_PROGRESS_INTERVAL', '30')} seconds.",
            flush=True,
        )
        time.sleep(2)
        for _ in range(5):
            qmp(paths["qmp"], {
                "execute": "send-key",
                "arguments": {"keys": [{"type": "qcode", "data": "spc"}]},
            })
            time.sleep(1)

        timeout = int(os.environ.get("NEPTUNE_INSTALL_TIMEOUT", "10800"))
        progress_interval = int(os.environ.get("NEPTUNE_PROGRESS_INTERVAL", "30"))
        if progress_interval < 5:
            raise ValueError("NEPTUNE_PROGRESS_INTERVAL must be at least 5 seconds")
        deadline = time.monotonic() + timeout
        next_capture = 0.0
        previous_digest: str | None = None
        unchanged_captures = 0
        while qemu_process.poll() is None:
            now = time.monotonic()
            if now >= deadline:
                raise TimeoutError(f"Windows installation exceeded {timeout} seconds")
            if now >= next_capture:
                try:
                    capture = qmp(paths["qmp"], {
                        "execute": "screendump",
                        "arguments": {"filename": str(paths["screenshot"])},
                    })
                    if "error" in capture:
                        raise RuntimeError(str(capture["error"]))
                    digest = sha256(paths["screenshot"])
                    if previous_digest is None:
                        display = "display captured"
                    elif digest != previous_digest:
                        display = "display changed"
                        unchanged_captures = 0
                    else:
                        unchanged_captures += 1
                        display = f"display unchanged for {unchanged_captures} capture(s)"
                    previous_digest = digest
                    status = qmp(paths["qmp"], {"execute": "query-status"})
                    vm_status = str(status.get("return", {}).get("status", "unknown"))
                    elapsed = format_elapsed(now - started)
                    message = f"[{elapsed}] VM {vm_status}; {display}"
                    if unchanged_captures >= 10:
                        message += "; check the saved framebuffer if this is unexpected"
                    print(f"{message}; {paths['screenshot']}", flush=True)
                    InstallState(phase="installing", detail=message).save(state_file)
                except (OSError, RuntimeError, TimeoutError, ValueError) as error:
                    elapsed = format_elapsed(now - started)
                    print(f"[{elapsed}] Progress capture failed: {error}", flush=True)
                next_capture = now + progress_interval
            time.sleep(1)
        if qemu_process.returncode != 0:
            raise RuntimeError(f"QEMU exited with status {qemu_process.returncode}")

        InstallState(phase="installed", detail=installation_result(seed)).save(state_file)
        print("Windows installation completed and the guest marker was verified.", flush=True)
        return 0
    except Exception as error:
        InstallState(phase="install-failed", detail=str(error)).save(state_file)
        raise
    finally:
        stop_process(qemu_process)
        stop_process(tpm_process)
        if qemu_log:
            qemu_log.close()
        if tpm_log:
            tpm_log.close()


def render_node() -> str:
    nodes = sorted(Path("/dev/dri").glob("renderD*"))
    if not nodes:
        raise RuntimeError("no DRM render node is available")
    return str(nodes[0])


DISPLAY_MODES = ("gtk", "spice")
SHARE_MOUNT = Path("/mnt/share")
VIRTIOFSD = Path("/usr/lib/virtiofsd")


def display_mode() -> str:
    mode = os.environ.get("NEPTUNE_DISPLAY", "gtk").strip().lower() or "gtk"
    if mode not in DISPLAY_MODES:
        raise ValueError(
            f"NEPTUNE_DISPLAY must be one of {', '.join(DISPLAY_MODES)}; found {mode!r}"
        )
    return mode


def accelerated_display(mode: str, rendernode: str, spice_socket: Path) -> list[str]:
    """QEMU display arguments for the accelerated VM.

    "spice" renders headless and serves frames to remote-viewer over SPICE.
    QEMU refreshes that path on a fixed 30 ms timer. "gtk" presents the guest
    GL output in a local GTK window, which follows the host monitor's refresh
    rate and reports it to the guest through the virtio-gpu EDID.
    """
    gpu = ["-device", "virtio-vga-gl,blob=true,venus=on,neptune=true,hostmem=4G,event_idx=on"]
    if mode == "gtk":
        return gpu + ["-display", "gtk,gl=on,zoom-to-fit=off"]
    return gpu + [
        "-display", f"egl-headless,rendernode={rendernode}",
        "-spice", f"unix=on,addr={spice_socket},gl=off,disable-ticketing=on",
    ]


def share_arguments(tag: str, socket_path: Path, ram: str) -> list[str]:
    """QEMU arguments for a virtiofs share. vhost-user needs shared guest RAM."""
    return [
        "-object", f"memory-backend-memfd,id=neptune-ram,size={ram},share=on",
        "-machine", "memory-backend=neptune-ram",
        "-chardev", f"socket,id=neptune-fs,path={socket_path}",
        "-device", f"vhost-user-fs-pci,chardev=neptune-fs,tag={tag}",
    ]


def start_virtiofsd(paths: dict[str, Path]) -> tuple[subprocess.Popen[bytes], object]:
    paths["fs_socket"].unlink(missing_ok=True)
    log = paths["virtiofsd_log"].open("wb")
    # The container's root user is the invoking host user under rootless
    # Podman, so guest writes land with the host user's ownership. Podman's
    # default capability set lacks MKNOD and DAC_READ_SEARCH, and file handles
    # are not permitted rootless, so virtiofsd must not request either.
    process = subprocess.Popen([
        str(VIRTIOFSD),
        f"--socket-path={paths['fs_socket']}",
        f"--shared-dir={SHARE_MOUNT}",
        "--sandbox=none",
        "--cache=auto",
        "--inode-file-handles=never",
        "--modcaps=-mknod:-dac_read_search",
    ], stdout=log, stderr=subprocess.STDOUT)
    wait_for_socket(paths["fs_socket"], process)
    time.sleep(0.5)
    if process.poll() is not None:
        log.close()
        raise RuntimeError(f"virtiofsd exited during startup; see {paths['virtiofsd_log']}")
    return process, log


def start_vm(state_root: Path, state_file: Path) -> int:
    state = InstallState.load(state_file)
    # A SIGKILL or host crash can leave the persisted phase at "running" even
    # though the named Podman container is gone. The host launcher guarantees
    # that only one named VM container can exist, so that stale phase is safe
    # to recover here.
    if state.phase not in {"installed", "stopped", "running"}:
        raise ValueError(f"accelerated start requires installed state, found {state.phase}")
    mode = display_mode()
    share_tag = os.environ.get("NEPTUNE_SHARE_TAG", "").strip()
    if share_tag and not SHARE_MOUNT.is_dir():
        raise ValueError(f"NEPTUNE_SHARE_TAG is set but {SHARE_MOUNT} is not mounted")
    paths = prepare_vm_files(state_root)
    paths["fs_socket"] = paths["vm"] / "virtiofs.sock"
    paths["virtiofsd_log"] = paths["logs"] / "virtiofsd.log"
    tpm_process: subprocess.Popen[bytes] | None = None
    qemu_process: subprocess.Popen[bytes] | None = None
    viewer_process: subprocess.Popen[bytes] | None = None
    fs_process: subprocess.Popen[bytes] | None = None
    tpm_log = qemu_log = fs_log = None

    def terminate(_signum: int, _frame: object) -> None:
        stop_process(qemu_process)

    signal.signal(signal.SIGTERM, terminate)
    signal.signal(signal.SIGINT, terminate)
    try:
        tpm_process, tpm_log = start_tpm(paths)
        arguments = common_qemu(paths) + accelerated_display(mode, render_node(), paths["spice"])
        if share_tag:
            fs_process, fs_log = start_virtiofsd(paths)
            arguments += share_arguments(
                share_tag, paths["fs_socket"], os.environ.get("NEPTUNE_RAM", "8G"),
            )
        qemu_process, qemu_log = run_qemu(arguments, paths)
        if mode == "spice":
            wait_for_socket(paths["spice"], qemu_process)
            viewer = paths["vm"] / "viewer.vv"
            viewer.write_text(
                f"[virt-viewer]\ntype=spice\nunix-path={paths['spice']}\n", encoding="utf-8",
            )
            try:
                viewer_process = subprocess.Popen(["remote-viewer", str(viewer)])
            except OSError as error:
                print(f"Viewer could not start: {error}")
        InstallState(
            phase="running", detail=f"Neptune acceleration active ({mode} display)",
        ).save(state_file)
        result = qemu_process.wait()
        if result:
            raise RuntimeError(f"QEMU exited with status {result}")
        InstallState(phase="stopped", detail="VM powered off").save(state_file)
        return 0
    finally:
        stop_process(viewer_process)
        stop_process(qemu_process)
        stop_process(fs_process)
        stop_process(tpm_process)
        for log in (qemu_log, fs_log, tpm_log):
            if log:
                log.close()


def shutdown_vm(state_root: Path) -> int:
    qmp_socket = state_root / "vm/qmp.sock"
    if not qmp_socket.exists():
        raise RuntimeError("QMP socket is missing; the VM is not running")
    response = qmp(qmp_socket, {"execute": "system_powerdown"})
    if "error" in response:
        raise RuntimeError(f"guest shutdown request failed: {response['error']}")
    print("Guest shutdown requested.")
    return 0
