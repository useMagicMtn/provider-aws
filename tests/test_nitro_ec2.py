import hashlib
import json
import os
from pathlib import Path
import socketserver
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, call, patch

from botocore.stub import Stubber

from test_bridge import ROOT, api, bridge, load


host = load(ROOT / "sandbox/firecracker_host.py")
ACCOUNT = "123456789012"
INSTANCE = "i-1234567890abcdef0"
SCOPE = f"nitro-ec2/us-east-1/{ACCOUNT}/{INSTANCE}"
SESSION = "56f37d26-987b-41ff-ad5f-0f23383e1a2f"
DIGEST = "sha256:" + "b" * 64
SOURCE = "example.test/agent@" + DIGEST
PLATFORM = "linux/amd64"
SHAPE = {"vcpu": 2, "ram_mib": 4096, "disk_gib": 20}
CREATE = {"operation": "sandbox_create", "template": "image:" + SOURCE + "|" + SESSION,
          "allocation": {"offering_id": "linux-2cpu-4gib", "disk_gib": 20},
          "resources": SHAPE, "ttl_seconds": 60}

# Emulate only Firecracker's UDS-to-vsock handshake. Exercise the actual guest
# command handler on a temporary directory with no network or AWS credentials.
FAKE_FIRECRACKER = f"""#!{sys.executable}
import functools, json, os, runpy, socket, sys
assert sys.argv[1:3] == ['--no-api', '--config-file']
assert not any(name.startswith('AWS_') for name in os.environ)
config = json.load(open(sys.argv[3]))
assert config['enclave'] == dict(direct_mode=True, cpu_overcommit=True)
assert config['machine-config'] == dict(vcpu_count=2, mem_size_mib=4096)
assert config['drives'][0]['path_on_host'] == os.path.join(os.getcwd(), 'rootfs.ext4')
assert config['vsock']['guest_cid'] == 3
agent = runpy.run_path({str(ROOT / 'sandbox/agent.py')!r})
serve = agent['vsock_connection']
serve.__globals__['execute'] = functools.partial(agent['execute'], cwd=os.getcwd())
with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as server:
    server.bind(config['vsock']['uds_path'])
    server.listen()
    while True:
        conn, _ = server.accept()
        assert conn.makefile('rb').readline() == b'CONNECT 8080\\n'
        conn.sendall(b'OK 5555\\n')
        assert agent['SLOTS'].acquire(blocking=False)
        serve(conn)
"""


class Ec2Tests(unittest.TestCase):
    def setUp(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory(dir="/tmp"))).resolve()
        self.enterContext(patch.object(host, "GIB", 1024))
        binary = directory / "firecracker"
        binary.write_text(FAKE_FIRECRACKER)
        binary.chmod(0o755)
        images = directory / "images"
        folder = images / "source"
        folder.mkdir(parents=True)
        (folder / "rootfs.ext4").write_bytes(b"a" * 20 * host.GIB)
        (folder / "kernel").write_bytes(b"EFI")
        self.digest = "sha256:" + hashlib.sha256(host.manifest(folder, PLATFORM)).hexdigest()
        self.folder = folder.rename(images / self.digest[7:])
        self.worker = host.Worker(SCOPE, PLATFORM, images, directory, str(binary))
        address = str(directory / "worker.sock")
        server = self.enterContext(socketserver.ThreadingUnixStreamServer(address, host.Handler))
        server.worker = self.worker
        thread = threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True)
        thread.start()
        self.addCleanup(server.shutdown)
        self.enterContext(patch.object(bridge, "FIRECRACKER_SOCKET", address))
        self.options = {
            "sandbox_backend": "nitro-ec2", "region": "us-east-1", "sandbox_platform": PLATFORM,
            "nitro_ec2_instance": INSTANCE, "firecracker_images": json.dumps({SOURCE: self.digest})}
        self.enterContext(patch.dict(os.environ, {bridge.SETUP_OPTIONS[k]: v for k, v in self.options.items()},
                                     clear=True))
        self.enterContext(patch.object(bridge, "caller_account", return_value=ACCOUNT))
        self.enterContext(patch.object(bridge, "CREDENTIAL", {"test": "unused"}))
        ec2 = api("ec2")
        self.enterContext(patch.object(bridge, "client", side_effect=lambda key, **kw: {"ec2": ec2}[key]))
        self.ec2 = self.enterContext(Stubber(ec2))

    def tearDown(self):
        with self.worker.lock:
            for machine in self.worker.machines.values():
                machine["stop"].set()
        self.wait_for_cleanup()
        self.ec2.assert_no_pending_responses()

    def wait_for_cleanup(self):
        for _ in range(150):
            if not self.worker.machines and not list(self.worker.state.glob("vm-*")):
                return
            time.sleep(0.02)
        self.fail("Firecracker process or disk survived termination")

    def parent(self, *, account=ACCOUNT, **changes):
        instance = {"InstanceId": INSTANCE, "State": {"Name": "running"}, "EnclaveOptions": {"Enabled": True},
                    "Architecture": "x86_64", **changes}
        self.ec2.add_response("describe_instances", {"Reservations": [{"Instances": [instance], "OwnerId": account}]},
                              {"InstanceIds": [INSTANCE]})

    def launch(self, **changes):
        self.parent()
        return bridge.dispatch({**CREATE, **changes})

    def test_setup_and_preparation_are_read_only(self):
        with patch.dict(os.environ, {}, clear=True):
            self.parent()
            result = bridge.configure_connection({"options": self.options})
            self.assertEqual(result["account"], ACCOUNT)
            self.assertEqual(result["configuration"]["MAGICMTN_AWS_NITRO_EC2_INSTANCE"], INSTANCE)
        self.parent()
        self.assertEqual(bridge.verify_connection(), ACCOUNT)
        self.parent()
        result = bridge.prepare_aws_image({PLATFORM: {"repository": "example.test/agent", "digest": DIGEST}})
        self.assertEqual(result["artifact"], self.digest)
        self.assertEqual(result["configuration"], {})
        self.assertFalse(self.worker.machines)

    def test_parent_scope_uses_imdsv2_without_fallback(self):
        token = Mock(status=200)
        token.read.return_value = b"short-lived"
        identity = Mock(status=200)
        identity.read.return_value = json.dumps({"region": "us-east-1", "accountId": ACCOUNT, "instanceId": INSTANCE})
        with patch.object(host.http.client, "HTTPConnection") as connect:
            conn = connect.return_value
            conn.getresponse.side_effect = [token, identity, Mock(status=403)]
            self.assertEqual(host.parent_scope(), SCOPE)
            connect.assert_called_once_with("169.254.169.254", timeout=3)
            self.assertEqual(conn.request.call_args_list, [
                call("PUT", "/latest/api/token", headers={"X-aws-ec2-metadata-token-ttl-seconds": "60"}),
                call("GET", "/latest/dynamic/instance-identity/document",
                     headers={"X-aws-ec2-metadata-token": "short-lived"})])
            with self.assertRaises(ValueError):
                host.parent_scope()
            self.assertEqual(conn.request.call_count, 3)

    def test_private_disks_and_independent_lifetimes(self):
        other = "c0a3c097-0c1e-48cc-a178-e2c09c8cc160"
        first = self.launch()
        disk = self.worker.machines[SESSION]["work"] / "rootfs.ext4"
        disk.write_bytes(b"changed by guest")
        with self.worker.lock:
            self.worker.starting.add(other)
        try:
            with self.assertRaises(bridge.ProviderFailure):
                self.launch(template="image:" + SOURCE + "|" + other)
        finally:
            with self.worker.lock:
                self.worker.starting.remove(other)
        self.launch(template="image:" + SOURCE + "|" + other)
        other_disk = self.worker.machines[other]["work"] / "rootfs.ext4"
        self.assertEqual(other_disk.read_bytes(), b"a" * 20 * host.GIB)
        bridge.dispatch({"operation": "terminate", "sandbox": first})
        self.assertTrue(other_disk.exists())
        self.assertFalse(self.worker.machines[other]["stop"].is_set())

    def test_exec_idempotent_launch_and_termination(self):
        sandbox = self.launch()
        self.assertTrue(sandbox["provider_id"].startswith(f"{SCOPE}/{SESSION}/"))
        self.assertEqual(self.launch(), sandbox)
        with self.assertRaises(bridge.ProviderFailure):
            self.launch(ttl_seconds=61)
        args = ["%s", "literal; $(false) 雪\n"]
        with patch.object(bridge, "NITRO_READY_SECONDS", 3):
            output = bridge.dispatch({"operation": "exec", "sandbox": sandbox, "command": "/usr/bin/printf",
                                      "args": args, "max_output_bytes": 128, "timeout_ms": 2000})
        self.assertEqual(output["stdout"], args[1])
        self.assertEqual(output["exit_code"], 0)
        status = {"operation": "sandbox_status", "sandbox": sandbox}
        self.assertEqual(bridge.dispatch(status), "running")
        terminate = {"operation": "terminate", "sandbox": sandbox}
        self.assertIsNone(bridge.dispatch(terminate))
        self.wait_for_cleanup()
        self.assertEqual(bridge.dispatch(status), "missing")
        self.assertIsNone(bridge.dispatch(terminate))
        replacement = self.launch()
        self.assertNotEqual(replacement["provider_id"], sandbox["provider_id"])
        with self.assertRaises(bridge.ProviderFailure):
            bridge.dispatch(terminate)
        self.assertFalse(self.worker.machines[SESSION]["stop"].is_set())

    def test_day_long_sandbox_keeps_its_deadline_across_duplicate_requests(self):
        before = time.monotonic()
        sandbox = self.launch(ttl_seconds=86400)
        deadline = self.worker.machines[SESSION]["expires"]
        self.assertGreaterEqual(deadline, before + 86400)
        self.assertLessEqual(deadline, time.monotonic() + 86400)
        self.assertEqual(self.launch(ttl_seconds=86400), sandbox)
        self.assertEqual(self.worker.machines[SESSION]["expires"], deadline)
        with self.assertRaises(bridge.ProviderFailure):
            self.launch(ttl_seconds=86401)

    def test_expiry_removes_process_and_disk_without_provider(self):
        self.launch(ttl_seconds=1)
        proc = self.worker.machines[SESSION]["process"]
        self.wait_for_cleanup()
        self.assertLess(proc.returncode, 0)

    def test_rejects_wrong_parent_and_changed_image(self):
        for changes in ({"account": "000000000000"}, {"State": {"Name": "stopped"}},
                        {"EnclaveOptions": {"Enabled": False}}, {"Architecture": "arm64"}):
            self.parent(**changes)
            with self.assertRaises(bridge.ProviderFailure):
                bridge.dispatch(CREATE)
        with patch.object(self.worker, "scope", SCOPE + "1"):
            with self.assertRaises(bridge.ProviderFailure):
                self.launch()
        (self.folder / "kernel").write_bytes(b"replaced")
        with self.assertRaises(bridge.ProviderFailure):
            self.launch()
        self.assertFalse(self.worker.machines)

    def test_rejects_foreign_or_malformed_handles(self):
        identifier = f"{SCOPE}/{SESSION}/" + "0" * 32
        for invalid in ("nitro-ec2/", identifier.replace(ACCOUNT, "000000000000"),
                        identifier.replace(INSTANCE, INSTANCE + "0"), identifier + "1"):
            with self.assertRaises(bridge.ProviderFailure):
                bridge.dispatch({"operation": "terminate", "sandbox": {"provider_id": invalid}})

    def test_failed_launch_removes_private_files(self):
        with patch.object(host.subprocess, "Popen", side_effect=OSError):
            with self.assertRaises(bridge.ProviderFailure):
                self.launch()
        self.wait_for_cleanup()
