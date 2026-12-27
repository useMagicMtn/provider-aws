"""Provider side of the local EC2 Firecracker worker protocol."""

import socket

FIRECRACKER_SOCKET = "/run/magicmtn-nitro/worker.sock"


class NitroEc2:
    def __init__(self, account, region, platform):
        self.instance = os.environ.get("MAGICMTN_AWS_NITRO_EC2_INSTANCE", "")
        require(re.fullmatch(r"i-(?:[a-f0-9]{8}|[a-f0-9]{17})", self.instance),
                "configure the local Nitro EC2 parent instance ID")
        self.account, self.region, self.platform = account, region, platform
        self.scope = f"nitro-ec2/{region}/{account}/{self.instance}"

    def worker(self, operation, **values):
        # Call only the host-managed socket. Never forward the broker envelope.
        payload = {"scope": self.scope, "platform": self.platform, "operation": operation, **values}
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
            timeout = 70 if operation in ("create", "prepare") else 8
            if operation == "exec":
                timeout += values["body"]["timeout_ms"] / 1000
            conn.settimeout(timeout)
            conn.connect(FIRECRACKER_SOCKET)
            conn.sendall(json.dumps(payload, ensure_ascii=False).encode() + b"\n")
            with conn.makefile("rb") as reader:
                line = reader.readline(192 * 1024)
        require(line.endswith(b"\n"), "missing or oversized Firecracker worker reply")
        result = json.loads(line)
        require(result.get("scope") == self.scope, "Firecracker parent identity changed")
        if result.get("error") == "pending":
            if operation == "status":
                return "pending"
            raise ProviderFailure(NITRO_NOT_READY, "upstream_unavailable")
        if result.get("error"):
            raise ProviderFailure("Firecracker worker rejected the operation", "upstream_unavailable",
                                  action="Check the parent, image digest, guest agent and available Nitro capacity.")
        return result["ok"]

    def verify(self):
        api = client("ec2", connect_timeout=3, read_timeout=6)
        require(api.meta.region_name == self.region, "Nitro EC2 region changed")
        reservations = api.describe_instances(InstanceIds=[self.instance])["Reservations"]
        require(len(reservations) == 1 and reservations[0].get("OwnerId") == self.account
                and len(reservations[0]["Instances"]) == 1, "invalid EC2 parent ownership")
        parent = reservations[0]["Instances"][0]
        require(parent.get("InstanceId") == self.instance and parent.get("State", {}).get("Name") == "running"
                and parent.get("EnclaveOptions", {}).get("Enabled") is True
                and parent.get("Architecture") == ("arm64" if self.platform == "linux/arm64" else "x86_64"),
                "expected a running Nitro-enabled EC2 parent of the selected architecture")
        require(self.worker("verify") is True, "Firecracker worker unavailable")

    def prepare(self, image):
        self.verify()
        require(re.fullmatch(r"sha256:[a-f0-9]{64}", image) and self.worker("prepare", image=image) == image,
                "Firecracker image verification failed")

    def create(self, image, session, ttl, resources):
        require(re.fullmatch(r"sha256:[a-f0-9]{64}", image), "invalid Firecracker image digest")
        self.verify()
        shape = resources or {"vcpu": 2, "ram_mib": 4096, "disk_gib": 20}
        identifier = self.worker("create", image=image, session=session, ttl=ttl, resources=shape)
        require(re.fullmatch("[0-9a-f]{32}", identifier), "invalid Firecracker launch identity")
        return identifier

    def status(self, session, identifier):
        result = self.worker("status", session=session, identifier=identifier)
        if result == "pending":
            raise ProviderFailure(NITRO_NOT_READY, "upstream_unavailable")
        require(result in ("running", "stopped", "missing"), "invalid Firecracker state")
        return result

    def terminate(self, session, identifier):
        require(self.worker("terminate", session=session, identifier=identifier) is None,
                "invalid Firecracker termination reply")

    def execute(self, session, identifier, body, ready_by):
        # Probe boot readiness without submitting the command. Never repeat exec.
        try:
            with nitro_deadline(ready_by):
                while True:
                    state = self.worker("status", session=session, identifier=identifier)
                    if state != "pending":
                        require(state == "running", "Firecracker sandbox is no longer active")
                        break
                    time.sleep(0.25)
        except NitroWaitExpired:
            raise ProviderFailure(NITRO_NOT_READY, "upstream_unavailable") from None
        return self.worker("exec", session=session, identifier=identifier, body=body)
