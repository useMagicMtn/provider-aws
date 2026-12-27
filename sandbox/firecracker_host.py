"""Local, unprivileged Nitro Sandbox worker for a single EC2 parent."""

import argparse
import fcntl
import hashlib
import http.client
import json
import os
from pathlib import Path
import platform
import re
import shutil
import socket
import socketserver
import subprocess
import threading
import time
import uuid

SOCKET = Path("/run/magicmtn-nitro/worker.sock")
GIB = 1024**3
MAX_FRAME = 192 * 1024


def check(condition):
    if not condition:
        raise ValueError("invalid worker request or host configuration")


def parent_scope():
    # IMDSv2 only. No provider credentials or account defaults in this service.
    metadata = http.client.HTTPConnection("169.254.169.254", timeout=3)
    try:
        metadata.request("PUT", "/latest/api/token", headers={"X-aws-ec2-metadata-token-ttl-seconds": "60"})
        response = metadata.getresponse()
        check(response.status == 200)
        token = response.read(4096).decode()
        metadata.request("GET", "/latest/dynamic/instance-identity/document",
                         headers={"X-aws-ec2-metadata-token": token})
        response = metadata.getresponse()
        check(response.status == 200)
        identity = json.loads(response.read(16384))
        return "nitro-ec2/{region}/{accountId}/{instanceId}".format(**identity)
    finally:
        metadata.close()


def checksum(path, copy_to=None):
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
            if copy_to is not None:
                copy_to.write(block)
    return digest.hexdigest()


def manifest(folder, target, copy_to=None):
    return json.dumps({"platform": target, "kernel": checksum(folder / "kernel"),
                       "rootfs": checksum(folder / "rootfs.ext4", copy_to)}, sort_keys=True).encode()


def bundle(images, digest, target, copy_to=None, max_size=None):
    check(re.fullmatch(r"sha256:[0-9a-f]{64}", digest))
    folder = images / digest[7:]
    if max_size is not None:
        check(0 < (folder / "rootfs.ext4").stat().st_size <= max_size)
    check(hashlib.sha256(manifest(folder, target, copy_to)).hexdigest() == digest[7:])
    return folder


def configure_vm(images, digest, target, work, resources):
    cpu, mem, disk = (resources[k] for k in ("vcpu", "ram_mib", "disk_gib"))
    check(all(type(n) is int for n in (cpu, mem, disk)) and 5 <= disk <= 100
          and (cpu, mem) in ((1, 1024), (1, 2048), (2, 4096), (2, 8192), (4, 8192)))
    drive = work / "rootfs.ext4"
    # Hash the exact bytes copied into this guest, reading the source only once.
    with drive.open("xb") as output:
        folder = bundle(images, digest, target, output, disk * GIB)
    if drive.stat().st_size < disk * GIB:
        os.truncate(drive, disk * GIB)
        subprocess.run(["resize2fs", drive], check=True, timeout=20, stdin=subprocess.DEVNULL,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    config = {
        "enclave": {"direct_mode": True, "cpu_overcommit": True},
        "machine-config": {"vcpu_count": cpu, "mem_size_mib": mem},
        "boot-source": {"kernel_image_path": str(folder / "kernel")},
        "drives": [{"drive_id": "rootfs", "is_root_device": True,
                    "path_on_host": str(drive), "is_read_only": False}],
        "vsock": {"guest_cid": 3, "uds_path": str(work / "guest.sock")},
    }
    path = work / "vm.json"
    path.write_text(json.dumps(config))
    return path


def guest(work, body=None):
    # Firecracker multiplexes guest vsock ports through its per-VM Unix socket.
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
        conn.settimeout(2)
        conn.connect(str(work / "guest.sock"))
        conn.sendall(b"CONNECT 8080\n")
        with conn.makefile("rb") as reader:
            check(re.fullmatch(rb"OK [0-9]+\n", reader.readline(64)))
            conn.settimeout(33 if body else 2)
            conn.sendall(json.dumps(body, ensure_ascii=False).encode() + b"\n")
            line = reader.readline(MAX_FRAME)
            check(line.endswith(b"\n"))
            return json.loads(line)


class Pending(Exception):
    pass


class Worker:
    def __init__(self, scope, target, images, state, binary):
        self.scope, self.target, self.images, self.state, self.binary = scope, target, images, state, binary
        self.lock = threading.Lock()
        self.starting = set()
        self.machines = {}

    def launch(self, request):
        session, ttl = request["session"], request["ttl"]
        check(type(ttl) is int and 1 <= ttl <= 28800)
        spec = (request["image"], request["resources"], ttl)
        # A duplicate request must never change the original deadline or disk.
        with self.lock:
            active = self.machines.get(session)
            if active:
                check(active["spec"] == spec and active["process"].poll() is None)
                return active["id"]
            if session in self.starting:
                raise Pending()
            self.starting.add(session)
        try:
            identifier = uuid.uuid4().hex
            work = self.state / ("vm-" + identifier)
            work.mkdir(mode=0o700)
            try:
                config = configure_vm(self.images, request["image"], self.target, work, request["resources"])
                proc = subprocess.Popen([self.binary, "--no-api", "--config-file", config],
                                        cwd=work, env={}, stdin=subprocess.DEVNULL,
                                        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            except BaseException:
                shutil.rmtree(work)
                raise
            machine = {"id": identifier, "spec": spec, "process": proc, "work": work,
                       "expires": time.monotonic() + ttl, "stop": threading.Event()}
            with self.lock:
                self.machines[session] = machine
            try:
                threading.Thread(target=self.reap, args=(session, machine), daemon=True).start()
            except BaseException:
                machine["stop"].set()
                self.reap(session, machine)
                raise
            return identifier
        finally:
            with self.lock:
                self.starting.remove(session)

    def reap(self, session, machine):
        proc = machine["process"]
        while proc.poll() is None:
            remaining = machine["expires"] - time.monotonic()
            if remaining <= 0 or machine["stop"].wait(min(remaining, 0.5)):
                proc.kill()
                break
        proc.wait()
        with self.lock:
            del self.machines[session]
        shutil.rmtree(machine["work"])

    def handle(self, request):
        check(request["scope"] == self.scope and request["platform"] == self.target)
        op = request["operation"]
        if op == "verify":
            return True
        if op == "prepare":
            bundle(self.images, request["image"], self.target)
            return request["image"]
        session = request["session"]
        check(str(uuid.UUID(session)) == session and uuid.UUID(session).int)
        if op == "create":
            return self.launch(request)
        check(op in ("status", "terminate", "exec"))
        with self.lock:
            machine = self.machines.get(session)
            if machine is None:
                check(op != "exec")
                return "missing" if op == "status" else None
            check(machine["id"] == request["identifier"])
            if op == "terminate":
                machine["stop"].set()
        proc = machine["process"]
        if op == "terminate":
            proc.wait(timeout=5)
            return None
        if proc.poll() is not None or machine["stop"].is_set() or time.monotonic() >= machine["expires"]:
            check(op == "status")
            return "stopped"
        try:
            check(guest(machine["work"]) == {"agent_version": 1})
        except (OSError, ValueError):
            raise Pending() from None
        if op == "status":
            return "running"
        # No command replay on malformed output, disconnect or timeout.
        return guest(machine["work"], request["body"])


class Handler(socketserver.StreamRequestHandler):
    def handle(self):
        worker = self.server.worker
        self.connection.settimeout(5)
        result = {"scope": worker.scope}
        try:
            raw = self.rfile.readline(MAX_FRAME)
            check(raw.endswith(b"\n"))
            result["ok"] = worker.handle(json.loads(raw))
        except Pending:
            result["error"] = "pending"
        except Exception:
            result["error"] = "failed"
        self.wfile.write(json.dumps(result, ensure_ascii=False).encode() + b"\n")


def serve():
    check(os.geteuid() != 0 and os.access("/dev/nitro_enclaves", os.R_OK | os.W_OK))
    pool = Path("/sys/class/misc/nitro_enclaves/mem_pool")
    check(pool.is_dir() and (pool / "free").is_file())
    target = {"aarch64": "linux/arm64", "x86_64": "linux/amd64"}[platform.machine()]
    binary = shutil.which("firecracker")
    check(binary and shutil.which("resize2fs"))
    worker = Worker(parent_scope(), target, Path("/opt/magicmtn-nitro/images"),
                    Path("/var/lib/magicmtn-nitro"), binary)
    # systemd kills the entire service cgroup before restarting this worker.
    with (worker.state / "worker.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        for path in worker.state.iterdir():
            if re.fullmatch("vm-[a-f0-9]{32}", path.name) and path.is_dir():
                shutil.rmtree(path)
        SOCKET.unlink(missing_ok=True)
        with socketserver.ThreadingUnixStreamServer(str(SOCKET), Handler) as server:
            server.worker = worker
            SOCKET.chmod(0o660)
            server.serve_forever()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--digest", type=Path, help="Print the digest for a directory with kernel and rootfs.ext4")
    parser.add_argument("--platform", choices=("linux/amd64", "linux/arm64"))
    args = parser.parse_args()
    if args.digest and args.platform:
        print("sha256:" + hashlib.sha256(manifest(args.digest, args.platform)).hexdigest())
    elif args.digest or args.platform:
        parser.error("supply --digest and --platform together")
    else:
        serve()
