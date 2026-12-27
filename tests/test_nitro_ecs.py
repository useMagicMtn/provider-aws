import base64
import copy
import io
import json
import os
from pathlib import Path
import runpy
import tempfile
import unittest
from unittest.mock import patch

from botocore.stub import Stubber
from botocore.validate import validate_parameters

from test_bridge import ROOT, agent, api, bridge


ACCOUNT = "123456789012"
SESSION = "b2535b0b-7b2b-4740-936e-e07e62196d52"
TASK_ID = "1" * 32
PREFIX = f"arn:aws:ecs:us-east-1:{ACCOUNT}:"
CLUSTER = PREFIX + "cluster/lab"
DEFINITION = PREFIX + "task-definition/sandbox:7"
TASK = PREFIX + "task/lab/" + TASK_ID
DIGEST = "sha256:" + "a" * 64
SOURCE = "example.test/agent@" + DIGEST
IMAGE = ACCOUNT + ".dkr.ecr.us-east-1.amazonaws.com/test@" + DIGEST
OPTIONS = {
    "sandbox_backend": "nitro-ecs", "region": "us-east-1", "sandbox_platform": "linux/amd64",
    "nitro_ecs_cluster": "lab", "nitro_ecs_capacity_provider": "pool",
    "nitro_ecs_task_definition": DEFINITION, "nitro_ecs_subnets": "subnet-12345678",
    "nitro_ecs_security_groups": "sg-12345678", "nitro_images": json.dumps({SOURCE: IMAGE}),
}
ENV = {bridge.SETUP_OPTIONS[k]: v for k, v in OPTIONS.items()}
SCOPE = f"nitro-ecs/us-east-1/{ACCOUNT}/lab/{SESSION}/"
SANDBOX = {"provider_id": SCOPE + TASK_ID}
CREATE = {"operation": "sandbox_create", "template": "image:" + SOURCE + "|" + SESSION,
          "allocation": {"offering_id": "linux-2cpu-4gib", "disk_gib": 20},
          "resources": {"vcpu": 2, "ram_mib": 4096, "disk_gib": 20}, "ttl_seconds": 90000}
EXEC = {"operation": "exec", "sandbox": SANDBOX, "command": "printf",
        "args": ["literal; $(false) 雪\n"], "timeout_ms": 500, "max_output_bytes": 100}
TAGS = [{"key": "magicmtn-provider", "value": "aws-nitro-ecs-v1"},
        {"key": "magicmtn-session", "value": SESSION}]
DESCRIPTION = {
    "clusterArn": CLUSTER, "taskArn": TASK, "taskDefinitionArn": DEFINITION, "startedBy": SESSION,
    "capacityProviderName": "pool", "trustedExecutionSummary": {"isolationMode": "ISOLATED_SANDBOX"},
    "tags": TAGS, "lastStatus": "RUNNING", "desiredStatus": "RUNNING", "enableExecuteCommand": True,
    "containers": [{"name": "sandbox", "runtimeId": "runtime", "lastStatus": "RUNNING",
                    "managedAgents": [{"name": "ExecuteCommandAgent", "lastStatus": "RUNNING"}]}],
}
SESSION_DATA = {"sessionId": "session", "tokenValue": "private",
                "streamUrl": "wss://ssmmessages.us-east-1.amazonaws.com/v1/data-channel/session?role=publish"}


class EcsTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, {**ENV, "PATH": os.environ["PATH"]}, clear=True))
        self.enterContext(patch.object(bridge, "caller_account", return_value=ACCOUNT))
        self.enterContext(patch.object(bridge, "CREDENTIAL", {"test": "unused"}))
        clients = {key: api(key) for key in ("ecs", "ecr")}
        self.enterContext(patch.object(bridge, "client", side_effect=lambda key, **kw: clients[key]))
        self.ecs = self.enterContext(Stubber(clients["ecs"]))
        self.ecr = self.enterContext(Stubber(clients["ecr"]))

    def tearDown(self):
        self.ecs.assert_no_pending_responses()
        self.ecr.assert_no_pending_responses()

    def connection(self, *, enabled=True, isolation="ISOLATED_SANDBOX", image=IMAGE):
        self.ecs.add_response("describe_clusters", {"clusters": [{"clusterArn": CLUSTER, "status": "ACTIVE"}]},
                              {"clusters": ["lab"]})
        capacity = {"capacityProviderArn": PREFIX + "capacity-provider/pool", "name": "pool", "status": "ACTIVE",
                    "type": "MANAGED_INSTANCES", "cluster": CLUSTER,
                    "managedInstancesProvider": {"instanceLaunchTemplate": {
                        "nitroEnclavesEnabled": enabled,
                        "ec2InstanceProfileArn": f"arn:aws:iam::{ACCOUNT}:instance-profile/pool",
                        "networkConfiguration": {"subnets": ["subnet-12345678"]}}}}
        self.ecs.add_response("describe_capacity_providers", {"capacityProviders": [capacity]},
                              {"capacityProviders": ["pool"], "cluster": "lab"})
        if enabled:
            definition = {"taskDefinitionArn": DEFINITION, "status": "ACTIVE", "networkMode": "awsvpc",
                          "requiresCompatibilities": ["MANAGED_INSTANCES"],
                          "trustedExecutionConfiguration": {"isolationMode": isolation}, "cpu": "2048",
                          "memory": "4096", "taskRoleArn": f"arn:aws:iam::{ACCOUNT}:role/exec",
                          "containerDefinitions": [{"name": "sandbox", "user": "1000", "image": image}]}
            self.ecs.add_response("describe_task_definition", {"taskDefinition": definition},
                                  {"taskDefinition": DEFINITION})

    def describe(self, **changes):
        self.ecs.add_response("describe_tasks", {"tasks": [{**DESCRIPTION, **changes}]},
                              {"cluster": CLUSTER, "tasks": [TASK], "include": ["TAGS"]})

    def test_sample_task_definition_matches_ecs_model(self):
        spec = json.loads((ROOT / "examples/nitro-ecs-task.json").read_text())
        shape = api("ecs").meta.service_model.operation_model("RegisterTaskDefinition").input_shape
        validate_parameters(spec, shape)
        self.assertEqual(spec["trustedExecutionConfiguration"]["isolationMode"], "ISOLATED_SANDBOX")

    def test_agent_drops_privileges_before_reading_argv(self):
        command = bridge.nitro_command(EXEC)
        response = dict(stdout="ok", stderr="", elapsed_ms=1, exit_code=0, truncated=False, timed_out=False)
        frame = base64.b64encode(json.dumps(command).encode()) + b"\n"
        output = self.enterContext(patch.object(agent.sys, "stdout", io.StringIO()))
        self.enterContext(patch.object(agent.sys, "stdin", io.TextIOWrapper(io.BytesIO(frame))))
        self.enterContext(patch.object(agent.signal, "alarm"))
        self.enterContext(patch.dict(os.environ, {"AWS_ACCESS_KEY_ID": "private"}))
        self.enterContext(patch.object(agent.os, "geteuid", side_effect=[0, 1000]))
        groups = self.enterContext(patch.object(agent.os, "setgroups"))
        gid = self.enterContext(patch.object(agent.os, "setgid"))
        uid = self.enterContext(patch.object(agent.os, "setuid"))

        def run(body):
            groups.assert_called_once_with([])
            gid.assert_called_once_with(1000)
            uid.assert_called_once_with(1000)
            self.assertNotIn("AWS_ACCESS_KEY_ID", os.environ)
            self.assertEqual(body, command)
            return response

        with patch.object(agent, "execute", side_effect=run):
            agent.ecs_stdio()
        ready, result = output.getvalue().strip().splitlines()
        self.assertEqual(ready, "MM-READY")
        self.assertEqual(json.loads(base64.b64decode(result.removeprefix("MM-RESULT "))), response)

    def test_startup_timeout_never_submits_command(self):
        with patch.object(bridge.shutil, "which", return_value="/unused"), \
                patch.object(bridge, "NITRO_READY_SECONDS", 0), \
                self.assertRaises(bridge.ProviderFailure) as error:
            bridge.dispatch(EXEC)
        self.assertEqual(error.exception.message, bridge.NITRO_NOT_READY)

    def test_read_only_setup_verification_and_preparation(self):
        with patch.dict(os.environ, {}, clear=True):
            self.connection()
            config = bridge.configure_connection({"options": OPTIONS})
            self.assertEqual(config["account"], ACCOUNT)
            self.assertEqual(config["configuration"]["MAGICMTN_AWS_NITRO_ECS_TASK_DEFINITION"], DEFINITION)
        self.connection()
        self.assertEqual(bridge.verify_connection(), ACCOUNT)
        self.connection()
        self.ecr.add_response("describe_images", {"imageDetails": [{
            "imageDigest": DIGEST, "registryId": ACCOUNT, "repositoryName": "test"}]},
            {"imageIds": [{"imageDigest": DIGEST}], "registryId": ACCOUNT, "repositoryName": "test"})
        result = bridge.prepare_aws_image({"linux/amd64": {"repository": "example.test/agent", "digest": DIGEST}})
        self.assertEqual(result["artifact"], IMAGE)
        self.assertEqual(result["configuration"], {})

    def test_essential_container_waits_for_the_full_requested_lifetime(self):
        with patch.object(agent.sys, "argv", ["agent.py", "--ecs-idle", "90000"]), \
                patch.object(agent.os, "makedirs"), patch.object(agent.time, "sleep") as sleep:
            runpy.run_path(str(ROOT / "sandbox/agent.py"), run_name="__main__")
        sleep.assert_called_once_with(90000)

    def test_launch_status_and_termination(self):
        self.connection()
        self.ecs.add_response("run_task", {"tasks": [DESCRIPTION]}, {
            "cluster": CLUSTER, "count": 1, "taskDefinition": DEFINITION,
            "capacityProviderStrategy": [{"capacityProvider": "pool", "weight": 1}],
            "networkConfiguration": {"awsvpcConfiguration": {"subnets": ["subnet-12345678"],
                                     "securityGroups": ["sg-12345678"], "assignPublicIp": "DISABLED"}},
            "enableExecuteCommand": True, "startedBy": SESSION, "clientToken": SESSION, "tags": TAGS,
            "overrides": {"containerOverrides": [{"name": "sandbox", "command":
                          ["python3", "-I", "/opt/magicmtn-agent.py", "--ecs-idle", "90000"]}]}})
        sandbox = bridge.dispatch(CREATE)
        self.assertEqual(sandbox["provider_id"], SANDBOX["provider_id"])
        self.assertEqual(sandbox["metadata"]["computer_resources"], CREATE["resources"])
        status = {"operation": "sandbox_status", "sandbox": sandbox}
        self.describe(lastStatus="PROVISIONING")
        with self.assertRaises(bridge.ProviderFailure) as error:
            bridge.dispatch(status)
        self.assertEqual(error.exception.code, "upstream_unavailable")
        self.describe()
        self.assertEqual(bridge.dispatch(status), "running")
        self.describe()
        self.ecs.add_response("stop_task", {}, {"cluster": CLUSTER, "task": TASK,
                                                "reason": "MagicMtn sandbox terminated"})
        self.assertIsNone(bridge.dispatch({"operation": "terminate", "sandbox": sandbox}))
        self.describe(lastStatus="STOPPED")
        self.assertEqual(bridge.dispatch(status), "stopped")
        for op in ("sandbox_status", "terminate"):
            self.ecs.add_response("describe_tasks", {"failures": [{"arn": TASK, "reason": "MISSING"}]})
            self.assertEqual(bridge.dispatch({"operation": op, "sandbox": sandbox}),
                             "missing" if op == "sandbox_status" else None)

    def test_rejects_invalid_or_changed_resources(self):
        for change in ({"isolation": "SHARED"}, {"isolation": "CONFIDENTIAL_SANDBOX"},
                       {"enabled": False}, {"image": IMAGE.replace("test@", "other@")}):
            self.connection(**change)
            with self.assertRaises(bridge.ProviderFailure):
                bridge.dispatch(CREATE)
        for change in ({"tags": []}, {"taskDefinitionArn": DEFINITION + "3"},
                       {"trustedExecutionSummary": {"isolationMode": "SHARED"}}, {"capacityProviderName": "wrong"},
                       {"startedBy": "different"}, {"clusterArn": CLUSTER + "other"}):
            self.describe(**change)
            with self.assertRaises(bridge.ProviderFailure):
                bridge.dispatch({"operation": "terminate", "sandbox": SANDBOX})
        with self.assertRaises(bridge.ProviderFailure):
            bridge.configure_connection({"options": {"nitro_ecs_cluster": "new"}})
        with patch.dict(os.environ, {"MAGICMTN_AWS_NITRO_ECS_TASK_DEFINITION": "sandbox:latest"}):
            with self.assertRaises(bridge.ProviderFailure):
                bridge.dispatch(CREATE)

    def test_resources_secrets_and_unsupported_operations(self):
        wrong = copy.deepcopy(CREATE)
        wrong["allocation"]["disk_gib"] = wrong["resources"]["disk_gib"] = 5
        self.connection()
        with self.assertRaises(bridge.ProviderFailure):
            bridge.dispatch(wrong)
        with patch.dict(os.environ, {"MAGICMTN_SANDBOX_SECRET_BINDING": "project"}):
            with self.assertRaises(bridge.ProviderFailure):
                bridge.dispatch(CREATE)
        for op in ("suspend", "resume"):
            with self.assertRaises(bridge.ProviderFailure) as failure:
                bridge.dispatch({"operation": op, "sandbox": SANDBOX})
            self.assertEqual(failure.exception.code, "unsupported_operation")

    def test_exec_uses_fixed_command_and_private_framed_session(self):
        self.describe()
        self.ecs.add_response("execute_command", {"clusterArn": CLUSTER, "taskArn": TASK,
                              "containerName": "sandbox", "session": SESSION_DATA}, {
            "cluster": CLUSTER, "task": TASK, "container": "sandbox", "interactive": True,
            "command": "python3 -I /opt/magicmtn-agent.py --ecs-stdio"})
        with tempfile.TemporaryDirectory() as tmp:
            plugin = Path(tmp) / "session-manager-plugin"
            plugin.write_text("""#!/usr/bin/env python3
import base64, json, os, sys
assert 'private' not in str(sys.argv)
assert json.loads(os.environ[sys.argv[1]])["tokenValue"] == "private"
assert 'AWS_ACCESS_KEY_ID' not in os.environ
assert json.loads(sys.argv[5])['Target'].endswith('_runtime')
print('Starting session...\\nMM-READY', flush=True)
req = json.loads(base64.b64decode(sys.stdin.readline()))
assert set(req) == {'command', 'args', 'timeout_ms', 'max_output_bytes'}
result = dict(stdout=req['args'][0], stderr='', exit_code=0, elapsed_ms=5, timed_out=False, truncated=False)
print('MM-RESULT ' + base64.b64encode(json.dumps(result).encode()).decode(), flush=True)
""")
            plugin.chmod(0o755)
            with patch.dict(os.environ, {"PATH": tmp + os.pathsep + os.environ["PATH"]}):
                self.assertEqual(bridge.dispatch(EXEC)["stdout"], EXEC["args"][0])

    def test_bad_exec_stream_and_oversize_response_are_rejected(self):
        with self.assertRaises(bridge.ProviderFailure):
            bridge.ecs_exec("/missing", "us-east-1", "task", dict(SESSION_DATA, streamUrl="wss://example.test"), {})
        with patch.object(bridge.NitroEcs, "execute", return_value={
                "stdout": "x" * 101, "stderr": "", "exit_code": 0, "elapsed_ms": 1,
                "timed_out": False, "truncated": False}):
            with self.assertRaises(bridge.ProviderFailure):
                bridge.dispatch(EXEC)
