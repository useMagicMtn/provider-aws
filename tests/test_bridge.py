import importlib.util
import io
import json
import os
from pathlib import Path
import tempfile
import sys
import unittest
import threading
import urllib.request
from unittest.mock import patch, Mock

import boto3
from botocore.stub import Stubber
from botocore.exceptions import ClientError
from botocore.response import StreamingBody

def setUpModule():
    global policy
    policy = patch.dict(os.environ, {"MAGICMTN_RPC_MAX_MESSAGE_BYTES": "1048576"})
    policy.start()


def tearDownModule():
    policy.stop()


ROOT = Path(__file__).resolve().parents[1]


def load(path):
    spec = importlib.util.spec_from_file_location(path.stem, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    if path.name == "aws_bridge.py":
        for name in ("nitro_eks.py", "nitro.py", "nitro_ecs.py", "nitro_ec2.py", "setup.py"):
            source = path.parent / name
            exec(compile(source.read_text(), str(source), "exec"), module.__dict__)
    return module


bridge = load(ROOT / "src/aws_bridge.py")
agent = load(ROOT / "sandbox/agent.py")
TAG = {"Key": "magicmtn-provider", "Value": "aws-v1"}
MODEL = "org/model"
REF = "sagemaker/test-model/models/" + MODEL
CFG_ARN = "arn:aws:sagemaker:us-east-1:123456789012:endpoint-config/test-model"
EP_ARN = "arn:aws:sagemaker:us-east-1:123456789012:endpoint/test-model"
MDL_ARN = "arn:aws:sagemaker:us-east-1:123456789012:model/test-model"


def api(service):
    return boto3.client(service, region_name="us-east-1", aws_access_key_id="test", aws_secret_access_key="test")


def spec(mode="serverless"):
    cfg = {"mode": mode, "image": "123456789012.dkr.ecr.us-east-1.amazonaws.com/chat:1", "execution_role_arn": "arn:aws:iam::123456789012:role/SageMaker"}
    if mode == "realtime":
        cfg["instance_type"] = "ml.g5.xlarge"
    return {"name": "test-model", "model": MODEL, "configuration": cfg}


class BridgeTests(unittest.TestCase):
    def test_models_list_filters_routes_and_preserves_pagination_without_mutations(self):
        bedrock = Mock()
        bedrock.list_inference_profiles.side_effect = [
            {"inferenceProfileSummaries": [
                {"inferenceProfileId": "us.openai.synthetic-chat", "inferenceProfileName": "Synthetic chat", "status": "ACTIVE"},
                {"inferenceProfileId": "us.anthropic.other", "status": "ACTIVE"}], "nextToken": "next"},
            {"inferenceProfileSummaries": []}]
        sagemaker = Mock()
        sagemaker.list_endpoints.return_value = {"Endpoints": [
            {"EndpointName": "owned", "EndpointArn": EP_ARN},
            {"EndpointName": "external", "EndpointArn": EP_ARN}]}
        sagemaker.list_tags.side_effect = [
            {"Tags": [TAG, {"Key": "magicmtn-model", "Value": "org/synthetic"}]}, {"Tags": []}]
        with patch.object(bridge, "bedrock_client", return_value=bedrock), patch.object(bridge, "client", return_value=sagemaker):
            models = bridge.discover_models({"bedrock_only": False})
        self.assertEqual([m['model']['id'] for m in models], ["sagemaker/owned/models/org/synthetic", "us.openai.synthetic-chat"])
        self.assertTrue(all(not m['deployment_required'] for m in models))
        self.assertEqual(bedrock.list_inference_profiles.call_args_list[1].kwargs['nextToken'], 'next')
        self.assertEqual([call[0] for call in sagemaker.method_calls], ['list_endpoints','list_tags','list_tags'])
        self.assertEqual([call[0] for call in bedrock.method_calls], ['list_inference_profiles','list_inference_profiles'])

    def test_catalog_allows_single_service_permissions_but_retains_transient_failures(self):
        bedrock, sagemaker = Mock(), Mock()
        denied = ClientError({'Error': {'Code': 'AccessDeniedException', 'Message': 'secret'}}, 'ListInferenceProfiles')
        bedrock.list_inference_profiles.side_effect = denied
        sagemaker.list_endpoints.return_value = {'Endpoints': []}
        with patch.object(bridge, 'bedrock_client', return_value=bedrock), patch.object(bridge, 'client', return_value=sagemaker):
            self.assertEqual(bridge.discover_models({'bedrock_only': False}), [])
        with patch.dict(os.environ, {'MAGICMTN_AWS_BEDROCK_ROLE_ARN': 'arn:aws:iam::123456789012:role/inference'}), patch.object(bridge, 'bedrock_client', return_value=bedrock):
            with self.assertRaises(ClientError):
                bridge.discover_models({'bedrock_only': True})
        bedrock.list_inference_profiles.side_effect = ClientError({'Error': {'Code': 'ThrottlingException'}}, 'ListInferenceProfiles')
        with patch.object(bridge, 'bedrock_client', return_value=bedrock):
            with self.assertRaises(ClientError):
                bridge.discover_models({'bedrock_only': False})

    def test_models_list_rejects_pagination_cycles_and_requires_bedrock_role(self):
        api = Mock()
        api.list_inference_profiles.return_value = {"inferenceProfileSummaries": [], "nextToken": "same"}
        with patch.object(bridge, "bedrock_client", return_value=api):
            with self.assertRaises(bridge.ProviderFailure):
                bridge.discover_models({"bedrock_only": False})
        self.assertEqual(api.list_inference_profiles.call_count, 2)
        with patch.dict(os.environ, {}, clear=True), patch.object(bridge, "bedrock_client") as create:
            with self.assertRaises(bridge.ProviderFailure):
                bridge.discover_models({"bedrock_only": True})
            create.assert_not_called()
        api.list_inference_profiles.return_value = {"inferenceProfileSummaries": []}
        with patch.dict(os.environ, {"MAGICMTN_AWS_BEDROCK_ROLE_ARN": "arn:aws:iam::123456789012:role/inference"}), patch.object(bridge, "bedrock_client", return_value=api), patch.object(bridge, "client") as create:
            self.assertEqual(bridge.discover_models({"bedrock_only": False}), [])
            create.assert_not_called()


    def test_upstream_failure_keys_remain_success_payload_data(self):
        payload = {'failure': {'error': {'message': 'private-upstream-text'}}}
        with patch.object(bridge, 'dispatch', return_value=payload), patch.object(bridge.sys, 'stdin', type('Input', (), {'buffer': io.BytesIO(b'[{}, null]')})()), patch.object(bridge.sys, 'stdout', new_callable=io.StringIO) as output:
            bridge.main()
        self.assertEqual(json.loads(output.getvalue()), {'ok': payload})

    def test_structured_error_preserves_status_code_and_request_id_without_private_data(self):
        error = ClientError({'Error': {'Code': 'ThrottlingException', 'Message': 'private-prompt secret-token'},
                             'ResponseMetadata': {'HTTPStatusCode': 429, 'RequestId': 'request-123',
                                                  'HTTPHeaders': {'retry-after':'30', 'set-cookie':'secret-token'}}}, 'InvokeModel')
        payload = bridge.failure(error, 'infer')['failure']
        self.assertEqual(payload['diagnostics']['reason'], 'rate_limited')
        self.assertEqual(payload['diagnostics']['upstream_status'], 429)
        self.assertEqual(payload['diagnostics']['retry_after_ms'], 30000)
        self.assertEqual(payload['diagnostics']['context']['request_id'], 'request-123')
        self.assertEqual(payload['diagnostics']['context']['aws_error_code'], 'ThrottlingException')
        self.assertFalse(payload['error']['retryable'])
        self.assertNotIn('private-prompt', json.dumps(payload))
        self.assertNotIn('secret-token', json.dumps(payload))
        payload = bridge.failure(RuntimeError('secret-token'), 'unknown-private-operation')['failure']
        self.assertEqual(payload['diagnostics']['context']['operation'], 'adapter')
        self.assertNotIn('secret-token', json.dumps(payload))
        self.assertNotIn('unknown-private-operation', json.dumps(payload))

    def test_bedrock_uses_invoke_model_and_us_profile(self):
        model = "us.openai.gpt-6.1-sol"
        body = {"model": model, "messages": [{"role":"user", "content":"hi"}], "stream": False}
        a = api("bedrock-runtime")
        payload = b'{"model":"test","choices":[]}'
        stream = StreamingBody(io.BytesIO(payload), len(payload))
        with Stubber(a) as stub, patch.object(bridge, "bedrock_client", return_value=a):
            stub.add_response("invoke_model", {"body": stream, "contentType":"application/json"},
                              {"modelId":model,"body":json.dumps(body).encode(),"contentType":"application/json","accept":"application/json"})
            self.assertEqual(bridge.dispatch({"operation":"infer", "target":model,"body":body})["model"], "test")
            stub.assert_no_pending_responses()
        self.assertTrue(stream._raw_stream.closed)

    def test_bedrock_assumes_only_configured_role_and_pins_runtime_endpoint(self):
        role = "arn:aws:iam::123456789012:role/magicmtn-bedrock-inference"
        source, assumed = Mock(), Mock()
        source.client.return_value.assume_role.return_value = {"Credentials": {
            "AccessKeyId":"temporary", "SecretAccessKey":"secret", "SessionToken":"token"}}
        with patch.dict(os.environ, {"AWS_REGION":"us-east-2", "MAGICMTN_AWS_BEDROCK_ROLE_ARN":role}), patch("boto3.Session", side_effect=[source, assumed]) as session:
            bridge.bedrock_client()
            source.client.return_value.assume_role.assert_called_once_with(RoleArn=role, RoleSessionName="magicmtn-bedrock", DurationSeconds=900)
            self.assertEqual(session.call_args.kwargs["aws_session_token"], "token")
            self.assertEqual(assumed.client.call_args.kwargs["endpoint_url"], "https://bedrock-runtime.us-east-2.amazonaws.com")
            self.assertEqual(assumed.client.call_args.kwargs["config"].retries, {"total_max_attempts":1})
        with patch.dict(os.environ, {"AWS_REGION":"eu-west-1"}), self.assertRaises(bridge.ProviderFailure):
            bridge.bedrock_client()

    def test_managed_bedrock_requires_explicit_role(self):
        with patch.dict(os.environ, {"MAGICMTN_RPC_MAX_MESSAGE_BYTES": "1048576"}, clear=True), patch.object(bridge, "bedrock_client") as client:
            with self.assertRaises(bridge.ProviderFailure):
                bridge.bedrock_infer({"target":"us.openai.gpt-6-sol", "body":{"model":"us.openai.gpt-6-sol","stream":False}, "require_bedrock_role":True})
            client.assert_not_called()

    def test_bedrock_rejects_redirects_and_model_mismatch_before_network(self):
        for model in ("global.openai.gpt-6-sol", "us.anthropic.claude", "https://example.com"):
            with self.assertRaises(bridge.ProviderFailure):
                bridge.bedrock_infer({"target":model,"body":{"model":model,"stream":False}})
        with self.assertRaises(bridge.ProviderFailure):
            bridge.bedrock_infer({"target":"us.openai.gpt-6-sol","body":{"model":"other","stream":False}})
        with patch.dict(os.environ, {"MAGICMTN_AWS_BEDROCK_ROLE_ARN":"configured"}), self.assertRaises(bridge.ProviderFailure):
            bridge.dispatch({"operation":"infer","target":"endpoints/test/models/model","body":{}})

    def test_create_both_modes_uses_real_aws_shapes_without_serving_capacity(self):
        for mode in ("serverless", "realtime"):
            with self.subTest(mode=mode):
                a = api("sagemaker")
                tags = [TAG, {"Key": "magicmtn-model", "Value": MODEL}]
                variant = {"VariantName": "AllTraffic", "ModelName": "test-model"}
                if mode == "serverless":
                    variant["ServerlessConfig"] = {"MemorySizeInMB": 6144, "MaxConcurrency": 10}
                else:
                    variant.update(InstanceType="ml.g5.xlarge", InitialInstanceCount=1, InitialVariantWeight=1.0)
                with Stubber(a) as stub:
                    stub.add_response("create_model", {"ModelArn": MDL_ARN}, {"ModelName": "test-model", "ExecutionRoleArn": spec(mode)["configuration"]["execution_role_arn"], "PrimaryContainer": {"Image": spec(mode)["configuration"]["image"]}, "Tags": tags})
                    stub.add_response("create_endpoint_config", {"EndpointConfigArn": CFG_ARN}, {"EndpointConfigName": "test-model", "ProductionVariants": [variant], "Tags": tags})
                    result = bridge.create_deployment(spec(mode), a)
                    self.assertEqual(result["state"], "stopped")
                    self.assertEqual(result["inference_model"], REF)
                    stub.assert_no_pending_responses()

    def test_reject_mixed_config_before_mutation(self):
        for changes in ({"instance_type": "ml.g5.xlarge"}, {"memory_size_mb": 7000}, {"max_concurrency": True}, {"typo": 1}):
            s = spec()
            s["configuration"].update(changes)
            with self.assertRaises(bridge.ProviderFailure):
                bridge.create_deployment(s, None)

    def config(self, stub, tags=True):
        stub.add_response("describe_endpoint_config", {"EndpointConfigName": "test-model", "EndpointConfigArn": CFG_ARN,
            "ProductionVariants": [{"VariantName": "AllTraffic", "ModelName": "test-model", "ServerlessConfig": {"MemorySizeInMB": 6144, "MaxConcurrency": 10}}], "CreationTime": 0}, {"EndpointConfigName": "test-model"})
        stub.add_response("list_tags", {"Tags": [TAG] if tags else []}, {"ResourceArn": CFG_ARN})

    def no_endpoint(self, stub):
        stub.add_client_error("describe_endpoint", "ValidationException", "Could not find endpoint test-model", expected_params={"EndpointName": "test-model"})

    def endpoint(self, stub, state="InService"):
        stub.add_response("describe_endpoint", {"EndpointName": "test-model", "EndpointArn": EP_ARN, "EndpointConfigName": "test-model", "EndpointStatus": state,
            "CreationTime": 0, "LastModifiedTime": 0}, {"EndpointName": "test-model"})
        stub.add_response("list_tags", {"Tags": [TAG]}, {"ResourceArn": EP_ARN})

    def test_start_creates_endpoint(self):
        a = api("sagemaker")
        with Stubber(a) as stub, patch.object(bridge, "client", return_value=a):
            self.config(stub)
            self.no_endpoint(stub)
            stub.add_response("create_endpoint", {"EndpointArn": EP_ARN}, {"EndpointName": "test-model", "EndpointConfigName": "test-model", "Tags": [TAG, {"Key": "magicmtn-model", "Value": MODEL}]})
            self.assertEqual(bridge.manage({"operation": "deployment_start", "resource": {"provider_id": REF}})["state"], "starting")
            stub.assert_no_pending_responses()

    def test_stop_preserves_config_and_reports_pending_teardown(self):
        a = api("sagemaker")
        with Stubber(a) as stub, patch.object(bridge, "client", return_value=a):
            self.config(stub)
            self.endpoint(stub)
            stub.add_response("delete_endpoint", {}, {"EndpointName": "test-model"})
            self.assertEqual(bridge.manage({"operation": "deployment_stop", "resource": {"provider_id": REF}})["state"], "stopping")
            stub.assert_no_pending_responses()

    def test_delete_requires_endpoint_to_disappear(self):
        a = api("sagemaker")
        with Stubber(a) as stub, patch.object(bridge, "client", return_value=a):
            self.config(stub)
            self.endpoint(stub, "Deleting")
            with self.assertRaises(bridge.ProviderFailure):
                bridge.manage({"operation": "deployment_delete", "resource": {"provider_id": REF}})
            stub.assert_no_pending_responses()

    def test_delete_artifacts_after_stop(self):
        a = api("sagemaker")
        with Stubber(a) as stub, patch.object(bridge, "client", return_value=a):
            self.config(stub)
            self.no_endpoint(stub)
            stub.add_response("delete_endpoint_config", {}, {"EndpointConfigName": "test-model"})
            stub.add_response("describe_model", {"ModelName": "test-model", "ModelArn": MDL_ARN, "CreationTime": 0, "ExecutionRoleArn": spec()["configuration"]["execution_role_arn"]}, {"ModelName": "test-model"})
            stub.add_response("list_tags", {"Tags": [TAG]}, {"ResourceArn": MDL_ARN})
            stub.add_response("delete_model", {}, {"ModelName": "test-model"})
            self.assertIsNone(bridge.manage({"operation": "deployment_delete", "resource": {"provider_id": REF}}))
            stub.assert_no_pending_responses()

    def test_management_rejects_unowned_resources(self):
        a = api("sagemaker")
        with Stubber(a) as stub, patch.object(bridge, "client", return_value=a):
            self.config(stub, tags=False)
            with self.assertRaises(bridge.ProviderFailure):
                bridge.manage({"operation": "deployment_stop", "resource": {"provider_id": REF}})
            stub.assert_no_pending_responses()

    def test_missing_is_not_every_validation_error(self):
        self.assertFalse(bridge.missing(ClientError({"Error": {"Code": "ValidationException", "Message": "invalid name"}}, "DescribeEndpoint")))
        self.assertFalse(bridge.missing(ClientError({"Error": {"Code": "AccessDeniedException", "Message": "not found"}}, "DescribeEndpoint")))

    def test_microvm_run_idempotency_version_and_region(self):
        a = api("lambda-microvms")
        session = "cee98b1a-b843-40f1-97d2-1bfc96c9c676"
        expected = {"imageIdentifier": "image-test", "imageVersion": "1.0", "clientToken": session,
            "ingressNetworkConnectors": ["arn:aws:lambda:us-east-1:aws:network-connector:aws-network-connector:ALL_INGRESS"],
            "idlePolicy": {"autoResumeEnabled": True, "maxIdleDurationSeconds": 900, "suspendedDurationSeconds": 28800}, "maximumDurationInSeconds": 28800}
        with Stubber(a) as stub, patch.object(bridge, "client", return_value=a), patch.dict(os.environ, {}, clear=True):
            stub.add_response("run_microvm", {"microvmId": "microvm-test", "state": "PENDING", "endpoint": "microvm-test.lambda-microvm.us-east-1.on.aws", "imageArn": "arn:aws:lambda:us-east-1:123456789012:microvm-image:image-test", "imageVersion": "1.0", "maximumDurationInSeconds": 28800, "startedAt": 0}, expected)
            r = bridge.dispatch({"operation": "sandbox_create", "template": "microvm:image-test@1.0|" + session})
            self.assertEqual(r["provider_id"], "microvm-test")
            self.assertEqual(r["metadata"]["region"], "us-east-1")
            self.assertNotIn("authToken", json.dumps(r))
            stub.assert_no_pending_responses()

    def test_secret_bindings_select_isolated_execution_roles_and_workload_environments(self):
        session = "cee98b1a-b843-40f1-97d2-1bfc96c9c676"
        bindings = {name: {"role_arn": f"arn:aws:iam::123456789012:role/{name}",
                           "secret_arn": f"arn:aws:secretsmanager:us-east-1:123456789012:secret:{name}"}
                    for name in ("alpha", "beta")}
        request = {"operation": "sandbox_create", "template": "microvm:image-test@1.0|" + session}
        client = Mock()
        client.meta.partition = "aws"
        client.meta.region_name = "us-east-1"
        client.run_microvm.return_value = {"microvmId": "mvm-test", "state": "PENDING"}
        client.get_microvm_image_version.return_value = {"hooks": {"microvmHooks": {"run": "ENABLED"}}}
        for name, binding in bindings.items():
            env = {"MAGICMTN_SANDBOX_SECRET_BINDING": name, "MAGICMTN_AWS_SECRET_BINDINGS": json.dumps(bindings)}
            with patch.dict(os.environ, env, clear=True), patch.object(bridge, "client", return_value=client):
                bridge.dispatch(request)
                launch = client.run_microvm.call_args.kwargs
                self.assertEqual(launch["executionRoleArn"], binding["role_arn"])
                arn = binding["secret_arn"]
                client.get_secret_value.return_value = {"ARN": arn, "SecretString": json.dumps({"j": name})}
                with patch.object(boto3, "client", return_value=client):
                    environment = agent.load_environment(launch["runHookPayload"])
                client.get_secret_value.assert_called_with(SecretId=arn)
                result = agent.execute({"command": sys.executable, "args": ["-c", "import os; print(os.environ['j'])"],
                                        "timeout_ms": 2000, "max_output_bytes": 100}, cwd="/", environment=environment)
                self.assertEqual(result["stdout"].strip(), name)
        client.get_microvm_image_version.return_value = {"hooks": {}}
        with patch.dict(os.environ, env, clear=True), patch.object(bridge, "client", return_value=client):
            with self.assertRaises(bridge.ProviderFailure):
                bridge.dispatch(request)
        self.assertEqual(client.run_microvm.call_count, 2)

    def test_resource_selected_microvm_pins_image_version_and_checks_baseline(self):
        session = "cee98b1a-b843-40f1-97d2-1bfc96c9c676"
        for cpu, memory, disk in [(1, 2048, 10), (2, 4096, 20), (4, 8192, 100)]:
            a = api("lambda-microvms")
            allocation = {"offering_id": f"linux-{cpu}cpu-{memory // 1024}gib", "disk_gib": disk}
            resources = {"vcpu": cpu, "ram_mib": memory, "disk_gib": disk}
            with Stubber(a) as stub, patch.object(bridge, "client", return_value=a), patch.dict(os.environ, {}, clear=True):
                stub.add_response("get_microvm_image", {"imageArn": "arn:aws:lambda:us-east-1:123456789012:microvm-image:image-test",
                    "name": "image-test", "state": "CREATED", "createdAt": 0, "latestActiveImageVersion": "1.0"}, {"imageIdentifier": "image-test"})
                stub.add_response("get_microvm_image_version", {"imageVersion": "1.0", "state": "SUCCESSFUL", "status": "ACTIVE",
                    "baseImageArn": "arn:aws:lambda:us-east-1:aws:microvm-image:base",
                    "buildRoleArn": "arn:aws:iam::123456789012:role/Build",
                    "codeArtifact": {"uri": "s3://test-bucket/image.zip"},
                    "imageArn": "arn:aws:lambda:us-east-1:123456789012:microvm-image:image-test", "createdAt": 0,
                    "resources": [{"minimumMemoryInMiB": memory}]}, {"imageIdentifier": "image-test", "imageVersion": "1.0"})
                stub.add_response("run_microvm", {"microvmId": "microvm-test", "state": "PENDING",
                    "endpoint": "microvm-test.lambda-microvm.us-east-1.on.aws",
                    "imageArn": "arn:aws:lambda:us-east-1:123456789012:microvm-image:image-test",
                    "imageVersion": "1.0", "maximumDurationInSeconds": 60, "startedAt": 0}, {
                    "imageIdentifier": "image-test", "imageVersion": "1.0", "clientToken": session,
                    "ingressNetworkConnectors": ["arn:aws:lambda:us-east-1:aws:network-connector:aws-network-connector:ALL_INGRESS"],
                    "idlePolicy": {"autoResumeEnabled": True, "maxIdleDurationSeconds": 900, "suspendedDurationSeconds": 28800},
                    "maximumDurationInSeconds": 60})
                result = bridge.dispatch({"operation": "sandbox_create", "template": "microvm:image-test|" + session,
                    "ttl_seconds": 60, "allocation": allocation, "resources": resources})
                self.assertEqual(result["metadata"]["computer_allocation"], allocation)
                self.assertEqual(result["metadata"]["image_version"], "1.0")
                stub.assert_no_pending_responses()

    def test_mismatched_microvm_size_fails_before_launch(self):
        a = Mock()
        a.get_microvm_image_version.return_value = {"imageVersion": "1.0", "state": "SUCCESSFUL", "status": "ACTIVE",
            "resources": [{"minimumMemoryInMiB": 2048}]}
        for resources in [{"vcpu": 2, "ram_mib": 4096, "disk_gib": 20},
                          {"vcpu": 1, "ram_mib": 2048, "disk_gib": 33}]:
            with self.assertRaises(bridge.ProviderFailure):
                bridge.validate_microvm_resources(a, "image-test", "1.0", resources)
        a.run_microvm.assert_not_called()

    def test_allocation_validation_precedes_aws_access(self):
        with patch.object(bridge, "client") as client:
            for disk in [True, 0, 101]:
                with self.assertRaises(bridge.ProviderFailure):
                    bridge.dispatch({"operation": "sandbox_create", "template": "microvm:invalid",
                        "allocation": {"offering_id": "linux-1cpu-2gib", "disk_gib": disk},
                        "resources": {"vcpu": 1, "ram_mib": 2048, "disk_gib": disk}})
            client.assert_not_called()

    def test_microvm_requested_lifetime_and_provider_cap(self):
        session = "cee98b1a-b843-40f1-97d2-1bfc96c9c676"
        for requested, maximum in ((1800, 1800), (43200, 28800)):
            a = api("lambda-microvms")
            with Stubber(a) as stub, patch.object(bridge, "client", return_value=a), patch.dict(os.environ, {}, clear=True):
                stub.add_response("run_microvm", {"microvmId": "microvm-test", "state": "PENDING",
                    "endpoint": "microvm-test.lambda-microvm.us-east-1.on.aws",
                    "imageArn": "arn:aws:lambda:us-east-1:123456789012:microvm-image:image-test",
                    "imageVersion": "1.0", "maximumDurationInSeconds": maximum, "startedAt": 0},
                    {"imageIdentifier": "image-test", "imageVersion": "1.0", "clientToken": session,
                     "ingressNetworkConnectors": ["arn:aws:lambda:us-east-1:aws:network-connector:aws-network-connector:ALL_INGRESS"],
                     "idlePolicy": {"autoResumeEnabled": True, "maxIdleDurationSeconds": 900, "suspendedDurationSeconds": 28800},
                     "maximumDurationInSeconds": maximum})
                bridge.dispatch({"operation": "sandbox_create", "template": "microvm:image-test@1.0|" + session,
                                 "ttl_seconds": requested})
                stub.assert_no_pending_responses()

    def test_microvm_lifecycle_actual_service_shapes(self):
        for op in ("terminate", "suspend", "resume"):
            a = api("lambda-microvms")
            with Stubber(a) as stub, patch.object(bridge, "client", return_value=a):
                stub.add_response(op + "_microvm", {}, {"microvmIdentifier": "microvm-test"})
                bridge.dispatch({"operation": op, "sandbox": {"provider_id": "microvm-test", "metadata": None}})
                stub.assert_no_pending_responses()

    def test_endpoint_rejects_credential_exfiltration(self):
        good = "microvm-test.lambda-microvm.us-east-1.on.aws"
        self.assertEqual(bridge.endpoint_url(good, "microvm-test", "us-east-1"), "https://" + good)
        live = "6ed09234-3611-dd2a-3052-24e37a16ea28.lambda-microvm.us-east-2.on.aws"
        self.assertEqual(bridge.endpoint_url(live, "microvm-test", "us-east-2"), "https://" + live)
        with self.assertRaises(bridge.ProviderFailure):
            bridge.endpoint_url(live, "microvm-test", "us-east-1")
        for bad in ("https://evil.com", "http://" + good, good + "/evil", good + ":8080", "user@" + good, good + "?a=1"):
            with self.assertRaises(bridge.ProviderFailure):
                bridge.endpoint_url(bad, "microvm-test", "us-east-1")

    def test_infer_invokes_endpoint_using_standard_runtime_api(self):
        a = api("sagemaker-runtime")
        raw = b'{"model":"org/model","choices":[]}'
        body = {"model": MODEL, "messages": [{"role": "user", "content": "hello"}], "stream": False}
        with Stubber(a) as stub, patch.object(bridge, "client", return_value=a):
            stub.add_response("invoke_endpoint", {"Body": StreamingBody(io.BytesIO(raw), len(raw)), "ContentType": "application/json"}, {"EndpointName": "test-model", "ContentType": "application/json", "Accept": "application/json", "Body": json.dumps(body).encode()})
            self.assertEqual(bridge.dispatch({"operation": "infer", "target": REF, "body": body})["model"], MODEL)
            stub.assert_no_pending_responses()

    def test_inference_obeys_host_policy_for_large_payloads(self):
        body = {"messages": [{"role": "user", "content": "x" * (5 * 1024 * 1024)}]}
        raw = json.dumps({"model": MODEL, "padding": "x" * (2 * 1024 * 1024)}).encode()
        with patch.dict(os.environ, {"MAGICMTN_RPC_MAX_MESSAGE_BYTES": "8388608"}), patch.object(bridge, "client") as client:
            client.return_value.invoke_endpoint.return_value = {"Body": io.BytesIO(raw)}
            self.assertEqual(bridge.dispatch({"operation": "infer", "target": REF, "body": body})["model"], MODEL)
            self.assertGreater(len(client.return_value.invoke_endpoint.call_args.kwargs["Body"]), 5 * 1024 * 1024)
        with patch.dict(os.environ, {"MAGICMTN_RPC_MAX_MESSAGE_BYTES": "1024"}), patch.object(bridge, "client") as client:
            with self.assertRaisesRegex(bridge.ProviderFailure, "message limit"):
                bridge.dispatch({"operation": "infer", "target": REF, "body": body})
            client.assert_not_called()

    def test_sensitive_error_body_never_disclosed(self):
        e = ClientError({"Error": {"Code": "AccessDeniedException", "Message": "secret-prompt secret-token"}}, "RunMicrovm")
        with patch.object(bridge, "dispatch", side_effect=e), patch.object(bridge.sys, "stdin", type("Input", (), {"buffer": io.BytesIO(b'[{}, null]')})()), patch.object(bridge.sys, "stdout", new_callable=io.StringIO) as out:
            bridge.main()
            self.assertNotIn("secret", out.getvalue())
            self.assertIn("AccessDeniedException", out.getvalue())

    def test_exec_uses_fresh_aws_endpoint_port_scoped_token_and_one_post(self):
        a = api("lambda-microvms")
        raw = {"stdout": "ok", "stderr": "", "exit_code": 0, "elapsed_ms": 1, "timed_out": False, "truncated": False}
        opener = Mock()
        opener.open.side_effect = [io.BytesIO(b'{"agent_version":1}'), io.BytesIO(json.dumps(raw).encode())]
        with Stubber(a) as stub, patch.object(bridge, "client", return_value=a), patch.object(bridge.urllib.request, "build_opener", return_value=opener):
            stub.add_response("get_microvm", {"microvmId": "microvm-test", "state": "RUNNING", "endpoint": "microvm-test.lambda-microvm.us-east-1.on.aws", "imageArn": "arn:aws:lambda:us-east-1:123456789012:microvm-image:image-test", "imageVersion": "1.0", "maximumDurationInSeconds": 28800, "startedAt": 0}, {"microvmIdentifier": "microvm-test"})
            stub.add_response("create_microvm_auth_token", {"authToken": {"X-aws-proxy-auth": "secret-token"}}, {"microvmIdentifier": "microvm-test", "expirationInMinutes": 1, "allowedPorts": [{"port": 8080}]})
            r = bridge.dispatch({"operation": "exec", "sandbox": {"provider_id": "microvm-test", "metadata": {"endpoint": "https://evil.com"}}, "command": "echo", "args": [], "timeout_ms": 1000, "max_output_bytes": 100})
            self.assertEqual(r, raw)
            calls = [call.args[0] for call in opener.open.call_args_list]
            self.assertEqual([r.get_method() for r in calls], ["GET", "POST"])
            self.assertEqual(calls[1].full_url, "https://microvm-test.lambda-microvm.us-east-1.on.aws/exec")
            self.assertEqual(calls[1].get_header("X-aws-proxy-auth"), "secret-token")
            self.assertNotIn("secret-token", json.dumps(r))
            stub.assert_no_pending_responses()

    def test_session_oci_mapping_requires_explicit_host_configuration(self):
        request = {"operation": "sandbox_create", "template": "image:example/agent:1|cee98b1a-b843-40f1-97d2-1bfc96c9c676"}
        with patch.dict(os.environ, {}, clear=True), patch.object(bridge, "client") as constructor:
            with self.assertRaises(bridge.ProviderFailure):
                bridge.dispatch(request)
            constructor.assert_not_called()
        a = api("lambda-microvms")
        with patch.dict(os.environ, {"MAGICMTN_AWS_MICROVM_IMAGES": '{"example/agent:1":"image-test@1.0"}'}, clear=True), patch.object(bridge, "client", return_value=a), patch.object(a, "run_microvm", return_value={"microvmId": "microvm-test", "state": "PENDING"}) as run:
            r = bridge.dispatch(request)
            self.assertEqual(run.call_args.kwargs["imageIdentifier"], "image-test")
            self.assertEqual(run.call_args.kwargs["imageVersion"], "1.0")
            self.assertEqual(r["metadata"]["source_image"], "example/agent:1")

    def test_status_reports_stopped_only_after_endpoint_disappears(self):
        a = api("sagemaker")
        with Stubber(a) as stub, patch.object(bridge, "client", return_value=a):
            self.config(stub)
            self.no_endpoint(stub)
            stub.add_response("describe_model", {"ModelName": "test-model", "ModelArn": MDL_ARN, "CreationTime": 0, "ExecutionRoleArn": spec()["configuration"]["execution_role_arn"]}, {"ModelName": "test-model"})
            stub.add_response("list_tags", {"Tags": [TAG]}, {"ResourceArn": MDL_ARN})
            result = bridge.manage({"operation": "deployment_status", "resource": {"provider_id": REF}})
            self.assertEqual(result["state"], "stopped")
            self.assertEqual(result["ready_replicas"], 0)
            stub.assert_no_pending_responses()

    def test_broker_credentials_override_host_chain_and_verify_stable_account(self):
        broker = {"AWS_ACCESS_KEY_ID": "broker-key", "AWS_SECRET_ACCESS_KEY": "broker-secret"}
        with patch.object(bridge, "CREDENTIAL", broker), patch.dict(os.environ, {
                "AWS_ACCESS_KEY_ID": "ambient-key", "AWS_SECRET_ACCESS_KEY": "ambient-secret",
                "AWS_SESSION_TOKEN": "ambient-token", "AWS_DEFAULT_REGION": "us-east-1"}):
            sts = bridge.client("sts")
            credentials = sts._request_signer._credentials
            self.assertEqual(credentials.access_key, "broker-key")
            self.assertEqual(credentials.secret_key, "broker-secret")
            self.assertIsNone(credentials.token)
            with Stubber(sts) as stub, patch.object(bridge, "client", return_value=sts):
                stub.add_response("get_caller_identity", {"Account": "123456789012",
                    "Arn": "arn:aws:iam::123456789012:user/test", "UserId": "test-user"}, {})
                self.assertEqual(bridge.dispatch({"operation": "verify_account"}), "123456789012")
                stub.assert_no_pending_responses()
        with patch.object(bridge, "CREDENTIAL", None), self.assertRaises(bridge.ProviderFailure):
            bridge.dispatch({"operation": "verify_account"})

    def test_sdk_retry_disabled(self):
        with patch.dict(os.environ, {"AWS_ACCESS_KEY_ID": "test", "AWS_SECRET_ACCESS_KEY": "test", "AWS_DEFAULT_REGION": "us-east-1", "AWS_ENDPOINT_URL": "http://127.0.0.1:12345"}):
            a = bridge.client("lambda-microvms")
            self.assertEqual(a.meta.config.retries["total_max_attempts"], 1)
            self.assertEqual(a.meta.endpoint_url, "https://lambda.us-east-1.amazonaws.com")


class AgentTests(unittest.TestCase):
    def test_aws_build_hooks_accept_post(self):
        server = agent.ThreadingHTTPServer(("127.0.0.1", 0), agent.Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            for hook in ("ready", "validate"):
                url = f"http://127.0.0.1:{server.server_port}/aws/lambda-microvms/runtime/v1/{hook}"
                with urllib.request.urlopen(urllib.request.Request(url, data=b"{}")) as response:
                    self.assertEqual(response.status, 200)
                    self.assertEqual(json.load(response)["agent_version"], 1)
        finally:
            server.shutdown()
            server.server_close()
            thread.join()

    def test_run_hook_loads_once_and_rejects_binding_changes(self):
        server = agent.ThreadingHTTPServer(("127.0.0.1", 0), agent.Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        url = f"http://127.0.0.1:{server.server_port}/aws/lambda-microvms/runtime/v1/run"

        def run(payload):
            return urllib.request.urlopen(url, data=json.dumps({"runHookPayload": payload}).encode())

        try:
            with patch.object(agent, "load_environment", return_value={"TOKEN": "bound"}) as load:
                for _ in range(2):
                    with run("first") as response:
                        self.assertEqual(json.load(response), {"status": "ready"})
                with self.assertRaises(urllib.error.HTTPError) as rejected:
                    run("second")
                self.assertEqual(rejected.exception.code, 500)
                rejected.exception.close()
                load.assert_called_once_with("first")
                self.assertEqual(server.workload_environment, {"TOKEN": "bound"})
        finally:
            server.shutdown()
            server.server_close()
            thread.join()

    def run_command(self, program, args, timeout=1000, limit=1000):
        with tempfile.TemporaryDirectory() as cwd:
            return agent.execute({"command": program, "args": args, "timeout_ms": timeout, "max_output_bytes": limit}, cwd=cwd)

    def test_literal_arguments_and_nonzero_exit(self):
        r = self.run_command("/usr/bin/printf", ["%s", "$(echo injected);雪"])
        self.assertEqual(r["stdout"], "$(echo injected);雪")
        self.assertEqual(r["exit_code"], 0)
        r = self.run_command("/bin/sh", ["-c", "echo err >&2; exit 7"])
        self.assertEqual(r["exit_code"], 7)
        self.assertEqual(r["stderr"], "err\n")

    def test_timeout_kills_process_group(self):
        r = self.run_command("/bin/sh", ["-c", "sleep 10 & wait"], timeout=50)
        self.assertTrue(r["timed_out"])
        self.assertLess(r["elapsed_ms"], 1500)

    def test_noisy_output_is_drained_and_bounded(self):
        r = self.run_command(sys.executable, ["-c", "import os; exec(\"while True: os.write(1, b\'noise\' * 1000)\")"], timeout=100, limit=16)
        self.assertTrue(r["timed_out"])
        self.assertTrue(r["truncated"])
        self.assertLessEqual(len(r["stdout"].encode()) + len(r["stderr"].encode()), 16)

    def test_background_child_cannot_hold_pipes_open(self):
        r = self.run_command("/bin/sh", ["-c", "sleep 10 & echo done"], timeout=200)
        self.assertEqual(r["stdout"], "done\n")
        self.assertLess(r["elapsed_ms"], 1500)

    def test_validation(self):
        for bad in ({}, {"command": "echo", "args": [], "timeout_ms": True, "max_output_bytes": 1}):
            with self.assertRaises(ValueError):
                agent.validate(bad)


if __name__ == "__main__":
    unittest.main()
