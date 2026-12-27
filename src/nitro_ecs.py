"""Nitro tasks on ECS Managed Instances, with a fixed entry point for ECS Exec."""

import shutil


def ecs_setting(name, pattern):
    value = os.environ.get("MAGICMTN_AWS_NITRO_ECS_" + name, "")
    require(re.fullmatch(pattern, value), "missing or invalid Nitro ECS " + name.lower())
    return value


def ecs_network(name, prefix, maximum):
    values = ecs_setting(name, r"[a-z0-9,-]+").split(",")
    require(len(values) <= maximum and len(set(values)) == len(values)
            and all(re.fullmatch(prefix + r"-(?:[0-9a-f]{8}|[0-9a-f]{17})", v) for v in values),
            "invalid Nitro ECS network configuration")
    return values


class NitroEcs:
    def __init__(self, account, region, platform):
        self.account, self.region, self.platform = account, region, platform
        self.cluster = ecs_setting("CLUSTER", r"[\w-]{1,255}")
        self.capacity = ecs_setting("CAPACITY_PROVIDER", r"[\w-]{1,255}")
        self.prefix = f"arn:aws:ecs:{region}:{account}:"
        self.arn = self.prefix + "cluster/" + self.cluster
        self.definition = ecs_setting("TASK_DEFINITION",
                                      self.prefix + r"task-definition/[\w-]{1,255}:[1-9][0-9]*")
        self.network = {"subnets": ecs_network("SUBNETS", "subnet", 16),
                        "securityGroups": ecs_network("SECURITY_GROUPS", "sg", 5),
                        "assignPublicIp": "DISABLED"}
        self.scope = f"nitro-ecs/{region}/{account}/{self.cluster}"
        self.api = client("ecs", connect_timeout=3, read_timeout=7)
        require(self.api.meta.region_name == region, "ECS region changed")

    def verify(self):
        result = self.api.describe_clusters(clusters=[self.cluster])
        clusters = result.get("clusters", [])
        require(not result.get("failures") and len(clusters) == 1 and
                clusters[0].get("clusterArn") == self.arn and clusters[0].get("status") == "ACTIVE",
                "Nitro ECS cluster unavailable")
        result = self.api.describe_capacity_providers(cluster=self.cluster, capacityProviders=[self.capacity])
        providers = result.get("capacityProviders", [])
        require(not result.get("failures") and len(providers) == 1, "missing ECS capacity provider")
        provider = providers[0]
        template = provider.get("managedInstancesProvider", {}).get("instanceLaunchTemplate", {})
        require(provider.get("name") == self.capacity and provider.get("status") == "ACTIVE"
                and provider.get("cluster") in (self.cluster, self.arn)
                and provider.get("type") == "MANAGED_INSTANCES" and template.get("nitroEnclavesEnabled") is True
                and provider.get("capacityProviderArn", "").startswith(self.prefix + "capacity-provider/"),
                "expected an active Nitro-enabled ECS Managed Instances capacity provider")
        task = self.api.describe_task_definition(taskDefinition=self.definition)["taskDefinition"]
        require(task.get("taskDefinitionArn") == self.definition and task.get("status") == "ACTIVE"
                and "MANAGED_INSTANCES" in task.get("requiresCompatibilities", [])
                and task.get("trustedExecutionConfiguration", {}).get("isolationMode") == "ISOLATED_SANDBOX"
                and task.get("networkMode") == "awsvpc", "expected an isolated Nitro ECS task revision")
        runtime = task.get("runtimePlatform", {})
        arch = "ARM64" if self.platform == "linux/arm64" else "X86_64"
        require(runtime.get("cpuArchitecture", "X86_64") == arch
                and runtime.get("operatingSystemFamily", "LINUX") == "LINUX",
                "ECS task platform mismatch")
        containers = task.get("containerDefinitions", [])
        require(len(containers) == 1, "expected one ECS sandbox container")
        container = containers[0]
        require(container.get("name") == "sandbox" and container.get("essential", True)
                and not any(container.get(k) for k in ("entryPoint", "privileged", "readonlyRootFilesystem",
                                                      "mountPoints", "secrets", "environmentFiles"))
                and not container.get("restartPolicy", {}).get("enabled")
                and container.get("user") in ("1000", "1000:1000")
                and task.get("taskRoleArn", "").startswith(f"arn:aws:iam::{self.account}:role/"),
                "invalid ECS sandbox container configuration")
        require(re.fullmatch(rf"{self.account}\.dkr\.ecr\.{self.region}\.amazonaws\.com/"
                             r"[a-z0-9._/-]+@sha256:[0-9a-f]{64}", container.get("image", "")),
                "ECS task must pin an ECR digest in the selected account and region")
        self.image = container["image"]
        require(task.get("cpu", "").isdigit() and task.get("memory", "").isdigit()
                and int(task["cpu"]) > 0 and int(task["memory"]) > 0,
                "set ECS task CPU and memory explicitly")
        self.cpu, self.memory = int(task["cpu"]), int(task["memory"])

    def prepare(self, image):
        self.verify()
        require(self.image == image, "ECS task revision does not use the selected image")

    def task_arn(self, identifier):
        return self.prefix + f"task/{self.cluster}/{identifier}"

    def owned(self, task, session, identifier):
        tags = {item["key"]: item["value"] for item in task.get("tags", [])}
        require(task.get("taskArn") == self.task_arn(identifier) and task.get("clusterArn") == self.arn
                and task.get("taskDefinitionArn") == self.definition
                and task.get("startedBy") == session and task.get("capacityProviderName") == self.capacity
                and task.get("trustedExecutionSummary", {}).get("isolationMode") == "ISOLATED_SANDBOX"
                and tags.get("magicmtn-provider") == "aws-nitro-ecs-v1"
                and tags.get("magicmtn-session") == session, "ECS task ownership or isolation changed")

    def create(self, image, session, ttl, resources):
        self.prepare(image)
        if resources:
            require(resources["vcpu"] * 1024 == self.cpu and resources["ram_mib"] == self.memory
                    and resources["disk_gib"] == 20, "select the pinned ECS task shape and 20 GiB disk")
        result = self.api.run_task(
            cluster=self.arn, taskDefinition=self.definition, count=1,
            capacityProviderStrategy=[{"capacityProvider": self.capacity, "weight": 1}],
            networkConfiguration={"awsvpcConfiguration": self.network},
            enableExecuteCommand=True, clientToken=session, startedBy=session,
            tags=[{"key": "magicmtn-provider", "value": "aws-nitro-ecs-v1"},
                  {"key": "magicmtn-session", "value": session}],
            overrides={"containerOverrides": [{"name": "sandbox", "command": [
                "python3", "-I", NITRO_AGENT, "--ecs-idle", str(ttl)]}]})
        tasks = result.get("tasks", [])
        require(len(tasks) == 1 and not result.get("failures"), "ECS task launch failed; reconcile by session")
        task = tasks[0]
        identifier = task.get("taskArn", "").split("/")[-1]
        require(re.fullmatch("[0-9a-f]{32}", identifier) and task["taskArn"] == self.task_arn(identifier)
                and task.get("clusterArn") == self.arn and task.get("taskDefinitionArn") == self.definition
                and task.get("trustedExecutionSummary", {}).get("isolationMode") == "ISOLATED_SANDBOX",
                "unexpected ECS task launch identity or isolation; reconcile by session")
        return identifier

    def task(self, session, identifier):
        arn = self.task_arn(identifier)
        result = self.api.describe_tasks(cluster=self.arn, tasks=[arn], include=["TAGS"])
        failures = result.get("failures", [])
        tasks = result.get("tasks", [])
        if not tasks and len(failures) == 1 and failures[0].get("arn") == arn and failures[0].get("reason") == "MISSING":
            return None
        require(not failures and len(tasks) == 1, "could not verify ECS task")
        self.owned(tasks[0], session, identifier)
        return tasks[0]

    def ready(self, task):
        if task.get("lastStatus") != "RUNNING" or task.get("desiredStatus") != "RUNNING":
            return None
        containers = [c for c in task.get("containers", []) if c.get("name") == "sandbox"]
        require(len(containers) == 1 and task.get("enableExecuteCommand"), "invalid ECS sandbox task")
        container = containers[0]
        if container.get("lastStatus") == "RUNNING" and any(
                a.get("name") == "ExecuteCommandAgent" and a.get("lastStatus") == "RUNNING"
                for a in container.get("managedAgents", [])):
            return container
        return None

    def status(self, session, identifier):
        task = self.task(session, identifier)
        if task is None:
            return "missing"
        if task.get("lastStatus") == "STOPPED":
            return "stopped"
        if self.ready(task):
            return "running"
        raise ProviderFailure(NITRO_NOT_READY, "upstream_unavailable")

    def terminate(self, session, identifier):
        task = self.task(session, identifier)
        if task and task.get("desiredStatus") != "STOPPED" and task.get("lastStatus") != "STOPPED":
            self.api.stop_task(cluster=self.arn, task=task["taskArn"], reason="MagicMtn sandbox terminated")

    def execute(self, session, identifier, body, ready_by):
        plugin = shutil.which("session-manager-plugin")
        require(plugin, "install the AWS Session Manager plugin to run commands on ECS")
        try:
            with nitro_deadline(ready_by):
                while True:
                    task = self.task(session, identifier)
                    require(task and task.get("desiredStatus") != "STOPPED", "ECS task is no longer active")
                    container = self.ready(task)
                    if container:
                        break
                    time.sleep(1)
                runtime = container.get("runtimeId", "")
                require(re.fullmatch(r"[a-zA-Z0-9_-]{1,256}", runtime), "invalid ECS container runtime")
                # Only the fixed agent command is visible to ECS and CloudTrail.
                result = self.api.execute_command(cluster=self.arn, task=task["taskArn"], container="sandbox",
                                                  command=f"python3 -I {NITRO_AGENT} --ecs-stdio", interactive=True)
        except NitroWaitExpired:
            raise ProviderFailure(NITRO_NOT_READY, "upstream_unavailable") from None
        require(result.get("clusterArn") == self.arn and result.get("taskArn") == task["taskArn"]
                and result.get("containerName") == "sandbox", "unexpected ECS Exec session identity")
        target = f"ecs:{self.cluster}_{identifier}_{runtime}"
        return ecs_exec(plugin, self.region, target, result["session"], body)


def ecs_exec(plugin, region, target, session, body):
    # Use the plugin's temporary environment input, never a bearer token in argv.
    stream = session["streamUrl"]
    url = urlsplit(stream)
    require(url.scheme == "wss" and url.netloc == f"ssmmessages.{region}.amazonaws.com"
            and url.path == "/v1/data-channel/" + session["sessionId"] and session.get("tokenValue"),
            "invalid ECS Exec stream endpoint")
    key = "AWS_SSM_START_SESSION_RESPONSE"
    env = {"PATH": os.environ["PATH"], key: json.dumps(session), "AWS_EC2_METADATA_DISABLED": "true"}
    args = [plugin, key, region, "StartSession", "", json.dumps({"Target": target}),
            f"https://ecs.{region}.amazonaws.com"]
    # The plugin adds banners. Wait for the agent to disable terminal echo and
    # line buffering before sending one framed request. Never replay an exec.
    wire = base64.b64encode(json.dumps(body, ensure_ascii=False).encode()) + b"\n"
    with subprocess.Popen(args, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL, env=env, start_new_session=True) as proc:
        try:
            with nitro_deadline(time.monotonic() + 10 + body["timeout_ms"] / 1000):
                seen, sent = 0, False
                while True:
                    line = proc.stdout.readline(192 * 1024)
                    seen += len(line)
                    require(line and seen <= 224 * 1024, "invalid ECS Exec response")
                    if line.strip() == b"MM-READY" and not sent:
                        proc.stdin.write(wire)
                        proc.stdin.flush()
                        sent = True
                    elif sent and line.startswith(b"MM-RESULT "):
                        return json.loads(base64.b64decode(line[10:].strip(), validate=True))
        except NitroWaitExpired:
            raise ProviderFailure("ECS Exec timed out; reconcile before retrying", "upstream_unavailable") from None
        finally:
            if proc.poll() is None:
                proc.kill()
