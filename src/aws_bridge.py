"""Embedded Boto3 transport. No SDK retries and no upstream error-body disclosure."""
import json
import os
import re
import sys
import time
import urllib.error
import uuid
import urllib.request
from urllib.parse import urlsplit

CREDENTIAL = None


class ProviderFailure(Exception):
    def __init__(self, message, code="invalid_request", *, upstream_status=None, reason=None, action=None):
        self.message, self.code = message, code
        self.upstream_status, self.reason, self.action = upstream_status, reason, action


def require(condition, message):
    if not condition:
        raise ProviderFailure(message)


def message_limit():
    limit = int(os.environ["MAGICMTN_RPC_MAX_MESSAGE_BYTES"])
    require(limit > 0, "invalid message limit")
    return limit


def name(value):
    require(isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?", value), "invalid SageMaker resource name")
    return value


def target(value, managed=False):
    parts = value.split("/", 3) if isinstance(value, str) else []
    require(len(parts) == 4 and parts[0] in (("sagemaker",) if managed else ("sagemaker", "endpoints")) and parts[2] == "models", "invalid SageMaker reference")
    name(parts[1])
    require(bool(parts[3]) and len(parts[3]) <= 512 and not any(c.isspace() or ord(c) < 32 for c in parts[3]), "invalid served model")
    return parts[1], parts[3]


def microvm_id(request):
    value = request["sandbox"]["provider_id"]
    require(isinstance(value, str) and re.fullmatch(r"(?:microvm|mvm)-[A-Za-z0-9-]{1,128}", value), "invalid MicroVM ID")
    return value


def credential_kwargs():
    if CREDENTIAL is None:
        return {}
    return {"aws_access_key_id": CREDENTIAL["AWS_ACCESS_KEY_ID"],
            "aws_secret_access_key": CREDENTIAL["AWS_SECRET_ACCESS_KEY"]}


def client(service, connect_timeout=5, read_timeout=70):
    import boto3
    from botocore.config import Config
    # Explicit broker credentials take precedence over the legacy host credential chain.
    # Disable retry even on mutations and model invocations.
    region = os.environ.get("MAGICMTN_AWS_REGION") or os.environ.get("AWS_DEFAULT_REGION")
    if CREDENTIAL is not None:
        region = region or os.environ.get("AWS_REGION")
    config = Config(connect_timeout=connect_timeout, read_timeout=read_timeout,
                    retries={"total_max_attempts": 1}, ignore_configured_endpoint_urls=True)
    return boto3.client(service, region_name=region, config=config, **credential_kwargs())


def bedrock_client(service="bedrock-runtime"):
    import boto3
    from botocore.config import Config
    region = bedrock_region()
    config = Config(signature_version="v4", connect_timeout=5, read_timeout=70,
                    retries={"total_max_attempts": 1}, ignore_configured_endpoint_urls=True)
    role = os.environ.get("MAGICMTN_AWS_BEDROCK_ROLE_ARN")
    session = boto3.Session(region_name=region, **credential_kwargs())
    if role:
        require(re.fullmatch(r"arn:aws:iam::[0-9]{12}:role/[\w+=,.@/-]+", role), "invalid Bedrock role ARN")
        credentials = session.client("sts", config=config).assume_role(
            RoleArn=role, RoleSessionName="magicmtn-bedrock", DurationSeconds=900)["Credentials"]
        session = boto3.Session(region_name=region, aws_access_key_id=credentials["AccessKeyId"],
                                aws_secret_access_key=credentials["SecretAccessKey"],
                                aws_session_token=credentials["SessionToken"])
    # Never use a configured endpoint or a bearer API key in place of the role.
    require(service in ("bedrock-runtime", "bedrock"), "invalid Bedrock service")
    return session.client(service, config=config,
                          endpoint_url=f"https://{service}.us-east-2.amazonaws.com")


def bedrock_infer(request):
    profile = request["target"]
    require(isinstance(profile, str) and re.fullmatch(r"us\.openai\.[A-Za-z0-9.:-]+", profile), "invalid US Bedrock OpenAI profile")
    require(request["body"].get("model") == profile and request["body"].get("stream") is False,
            "Bedrock model or stream mismatch")
    body = json.dumps(request["body"]).encode()
    require(len(body) <= message_limit(), "inference payload exceeds message limit")
    require(not request.get("require_bedrock_role") or bool(os.environ.get("MAGICMTN_AWS_BEDROCK_ROLE_ARN")),
            "managed Bedrock inference requires a data-plane role")
    response = bedrock_client().invoke_model(modelId=profile, contentType="application/json",
                                              accept="application/json", body=body)
    stream = response["body"]
    try:
        raw = stream.read(message_limit() + 1)
    finally:
        stream.close()
    require(len(raw) <= message_limit(), "inference response too large")
    return json.loads(raw)


def catalog_pages(api, operation, result_key, token_key, **arguments):
    seen = set()
    for _ in range(32):
        page = getattr(api, operation)(**arguments)
        items = page.get(result_key)
        require(isinstance(items, list), "invalid AWS model catalog page")
        yield from items
        token = page.get(token_key)
        if not token:
            return
        require(isinstance(token, str) and len(token) <= 4096 and token not in seen,
                "invalid AWS model catalog pagination")
        seen.add(token)
        arguments[token_key] = token
    raise ProviderFailure("AWS model catalog pagination exceeds its bounds")


def catalog_inventory(api, operation, result_key, token_key, *, optional=False, **arguments):
    from botocore.exceptions import ClientError
    try:
        return list(catalog_pages(api, operation, result_key, token_key, **arguments))
    except ClientError as error:
        # A general AWS connection can have access to only one inference service.
        # Authorization rejection means that service contributes no catalog;
        # transport, pagination, and other failures must retain the prior snapshot.
        if optional and error.response.get("Error", {}).get("Code") in ("AccessDenied", "AccessDeniedException"):
            return []
        raise


def discover_models(request):
    require(not request.get("bedrock_only") or bool(os.environ.get("MAGICMTN_AWS_BEDROCK_ROLE_ARN")),
            "Bedrock-only discovery requires a data-plane role")
    models = {}

    def add(identifier, display):
        require(isinstance(identifier, str) and 0 < len(identifier) <= 512,
                "invalid AWS model catalog identity")
        require(identifier not in models and len(models) < 4096, "duplicate or oversized AWS model catalog")
        models[identifier] = {"model": {"id": identifier, "name": display,
            "context_window": 4096, "max_tokens": 1024}, "deployment_required": False}

    # The adapter translates only US OpenAI profiles through Bedrock's native
    # invocation API. Other Bedrock families have different request schemas.
    for profile in catalog_inventory(bedrock_client("bedrock"), "list_inference_profiles",
                                 "inferenceProfileSummaries", "nextToken", maxResults=100,
                                 typeEquals="SYSTEM_DEFINED", optional=not request.get("bedrock_only")
                                 and not os.environ.get("MAGICMTN_AWS_BEDROCK_ROLE_ARN")):
        identifier = profile.get("inferenceProfileId")
        if (profile.get("status") == "ACTIVE" and isinstance(identifier, str)
                and re.fullmatch(r"us\.openai\.[A-Za-z0-9.:-]+", identifier)):
            display = profile.get("inferenceProfileName")
            require(isinstance(display, str) and display.strip(), "invalid AWS profile name")
            add(identifier, display)
    if not request.get("bedrock_only") and not os.environ.get("MAGICMTN_AWS_BEDROCK_ROLE_ARN"):
        api = client("sagemaker")
        for endpoint in catalog_inventory(api, "list_endpoints", "Endpoints", "NextToken",
                                          StatusEquals="InService", MaxResults=100, optional=True):
            endpoint_name = endpoint.get("EndpointName")
            name(endpoint_name)
            tags = {tag["Key"]: tag["Value"] for tag in
                    api.list_tags(ResourceArn=endpoint["EndpointArn"]).get("Tags", [])}
            # Only provider-owned deployments record their served model selector.
            if tags.get("magicmtn-provider") != "aws-v1":
                continue
            served = tags.get("magicmtn-model")
            require(isinstance(served, str) and 0 < len(served) <= 256
                    and all(c.isascii() and (c.isalnum() or c in "-_./:") for c in served),
                    "invalid SageMaker served model identity")
            add(f"sagemaker/{endpoint_name}/models/{served}", served)
    return [models[key] for key in sorted(models)]


def missing(error):
    # SageMaker uses ValidationException for missing resources as well as bad input.
    code = error.response.get("Error", {}).get("Code", "")
    message = error.response.get("Error", {}).get("Message", "").lower()
    return code == "ResourceNotFound" or (code == "ValidationException" and
           ("could not find" in message or "does not exist" in message or "not found" in message))


def describe(api, operation, **kwargs):
    from botocore.exceptions import ClientError
    try:
        return getattr(api, operation)(**kwargs)
    except ClientError as error:
        if missing(error):
            return None
        raise


def deployment_result(ref, state, replicas=None):
    _, model = target(ref, managed=True)
    return {"resource": {"provider_id": ref}, "model": model,
            "inference_model": ref, "state": state, "ready_replicas": replicas}


def owned(api, arn):
    tags = api.list_tags(ResourceArn=arn).get("Tags", [])
    require({"Key": "magicmtn-provider", "Value": "aws-v1"} in tags,
            "resource is not managed by this provider")


def config_for(api, resource):
    cfg = describe(api, "describe_endpoint_config", EndpointConfigName=resource)
    if cfg:
        owned(api, cfg["EndpointConfigArn"])
        variants = cfg["ProductionVariants"]
        require(len(variants) == 1 and variants[0]["ModelName"] == resource,
                "unexpected endpoint configuration")
    return cfg


def endpoint_for(api, resource):
    ep = describe(api, "describe_endpoint", EndpointName=resource)
    if ep:
        owned(api, ep["EndpointArn"])
        require(ep["EndpointConfigName"] == resource, "endpoint configuration changed outside this provider")
    return ep


def endpoint_state(ep):
    return {"Creating": "starting", "Updating": "starting", "SystemUpdating": "starting",
            "InService": "ready", "Deleting": "stopping", "Failed": "failed",
            "OutOfService": "failed", "UpdateRollbackFailed": "failed"}.get(ep["EndpointStatus"], "unknown")


def create_deployment(spec, api):
    resource = name(spec["name"])
    model = spec["model"]
    ref = f"sagemaker/{resource}/models/{model}"
    target(ref, managed=True)
    cfg = spec["configuration"]
    allowed = {"mode", "image", "execution_role_arn", "model_data_url", "environment",
               "instance_type", "initial_instance_count", "memory_size_mb", "max_concurrency", "provisioned_concurrency"}
    require(isinstance(cfg, dict) and not cfg.keys() - allowed, "unsupported deployment configuration")
    require(cfg.get("mode") in ("realtime", "serverless"), "mode must be realtime or serverless")
    require(isinstance(cfg.get("image"), str) and cfg["image"], "SageMaker-compatible ECR image required")
    require(isinstance(cfg.get("execution_role_arn"), str) and re.fullmatch(r"arn:aws[a-z-]*:iam::[0-9]{12}:role/[\w+=,.@/-]+", cfg["execution_role_arn"]), "execution role ARN required")
    container = {"Image": cfg["image"]}
    if "model_data_url" in cfg:
        require(isinstance(cfg["model_data_url"], str) and cfg["model_data_url"].startswith("s3://"), "model_data_url must be an S3 URI")
        container["ModelDataUrl"] = cfg["model_data_url"]
    if "environment" in cfg:
        require(isinstance(cfg["environment"], dict) and all(isinstance(k, str) and isinstance(v, str) for k, v in cfg["environment"].items()), "environment must contain strings")
        container["Environment"] = cfg["environment"]
    variant = {"VariantName": "AllTraffic", "ModelName": resource}
    if cfg["mode"] == "serverless":
        require(not {"instance_type", "initial_instance_count"} & cfg.keys(), "serverless does not accept instances or GPUs")
        memory, concurrency = cfg.get("memory_size_mb", 6144), cfg.get("max_concurrency", 10)
        require(type(memory) is int and memory in range(1024, 6145, 1024), "invalid serverless memory size")
        require(type(concurrency) is int and 1 <= concurrency <= 200, "invalid serverless concurrency")
        serverless = {"MemorySizeInMB": memory, "MaxConcurrency": concurrency}
        if "provisioned_concurrency" in cfg:
            pc = cfg["provisioned_concurrency"]
            require(type(pc) is int and 1 <= pc <= concurrency, "invalid provisioned concurrency")
            serverless["ProvisionedConcurrency"] = pc
        variant["ServerlessConfig"] = serverless
    else:
        require(not {"memory_size_mb", "max_concurrency", "provisioned_concurrency"} & cfg.keys(), "realtime does not accept serverless settings")
        require(isinstance(cfg.get("instance_type"), str) and re.fullmatch(r"ml\.[a-z0-9]+\.[a-z0-9]+", cfg["instance_type"]), "instance_type required")
        count = cfg.get("initial_instance_count", 1)
        require(type(count) is int and 1 <= count <= 100, "invalid instance count")
        variant.update(InstanceType=cfg["instance_type"], InitialInstanceCount=count, InitialVariantWeight=1.0)
    tags = [{"Key": "magicmtn-provider", "Value": "aws-v1"}, {"Key": "magicmtn-model", "Value": model}]
    require(len(model) <= 256, "deployment model name exceeds AWS tag limit")
    # No rollback on an ambiguous failure; names allow the caller to reconcile.
    api.create_model(ModelName=resource, ExecutionRoleArn=cfg["execution_role_arn"], PrimaryContainer=container, Tags=tags)
    api.create_endpoint_config(EndpointConfigName=resource, ProductionVariants=[variant], Tags=tags)
    return deployment_result(ref, "stopped", 0)


def manage(request):
    api = client("sagemaker")
    op = request["operation"]
    if op == "deployment_create":
        return create_deployment(request["spec"], api)
    ref = request["resource"]["provider_id"]
    resource, model = target(ref, managed=True)
    cfg = config_for(api, resource)
    ep = endpoint_for(api, resource)
    if op == "deployment_status":
        if ep:
            replicas = None
            if all("CurrentInstanceCount" in v for v in ep.get("ProductionVariants", [])) and ep.get("ProductionVariants"):
                replicas = sum(v["CurrentInstanceCount"] for v in ep["ProductionVariants"])
            return deployment_result(ref, endpoint_state(ep), replicas)
        remaining_model = describe(api, "describe_model", ModelName=resource)
        if remaining_model:
            owned(api, remaining_model["ModelArn"])
        return deployment_result(ref, "stopped" if cfg else ("failed" if remaining_model else "deleted"), 0)
    if op == "deployment_start":
        require(cfg is not None, "endpoint configuration missing; reconcile incomplete creation")
        if ep:
            return deployment_result(ref, endpoint_state(ep))
        tags = [{"Key": "magicmtn-provider", "Value": "aws-v1"}, {"Key": "magicmtn-model", "Value": model}]
        api.create_endpoint(EndpointName=resource, EndpointConfigName=resource, Tags=tags)
        return deployment_result(ref, "starting")
    if op == "deployment_stop":
        if ep and ep["EndpointStatus"] != "Deleting":
            api.delete_endpoint(EndpointName=resource)
        return deployment_result(ref, "stopping" if ep else "stopped", None if ep else 0)
    if op == "deployment_delete":
        # Explicit two-phase teardown avoids deleting a configuration still in use.
        require(ep is None, "stop and poll until stopped before deleting deployment artifacts")
        if cfg:
            api.delete_endpoint_config(EndpointConfigName=resource)
        mdl = describe(api, "describe_model", ModelName=resource)
        if mdl:
            owned(api, mdl["ModelArn"])
            api.delete_model(ModelName=resource)
        return None
    raise ProviderFailure("unsupported deployment operation", "unsupported_operation")


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def endpoint_url(endpoint, identifier, region):
    require(isinstance(endpoint, str), "MicroVM endpoint missing")
    value = endpoint if endpoint.startswith("https://") else "https://" + endpoint
    parsed = urlsplit(value)
    # Trust endpoint identity fetched from AWS, never persisted caller metadata.
    expected = f"{identifier}.lambda-microvm.{region}.on.aws"
    # Live endpoints use an independent UUID; documented examples use the ID.
    host = parsed.hostname or ""
    independent = re.fullmatch(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}\.lambda-microvm\." + re.escape(region) + r"\.on\.aws", host)
    require(parsed.scheme == "https" and (host == expected or independent) and parsed.port is None
            and not parsed.username and not parsed.password and parsed.path in ("", "/")
            and not parsed.query and not parsed.fragment, "unexpected MicroVM endpoint")
    return value.rstrip("/")


def computer_resources(request):
    """Validate the allocation across the Rust/Python boundary before AWS access."""
    if 'allocation' not in request and 'resources' not in request:
        return None
    allocation, resources = request.get('allocation'), request.get('resources')
    require(isinstance(allocation, dict) and set(allocation) == {'offering_id', 'disk_gib'}
            and isinstance(resources, dict) and set(resources) == {'vcpu', 'ram_mib', 'disk_gib'},
            "invalid computer allocation")
    require(all(type(resources[k]) is int for k in resources), "invalid computer resource values")
    cpu, memory, disk = resources['vcpu'], resources['ram_mib'], resources['disk_gib']
    require((cpu, memory) in ((1, 1024), (1, 2048), (2, 4096), (2, 8192), (4, 8192))
            and 5 <= disk <= 100 and type(allocation['disk_gib']) is int and allocation['disk_gib'] == disk
            and allocation['offering_id'] == f"linux-{cpu}cpu-{memory // 1024}gib",
            "unsupported computer allocation")
    return resources


def validate_microvm_resources(api, image, version, resources):
    # RunMicrovm has no sizing arguments. Pin the immutable image version whose
    # baseline matches the election, then let AWS provide its native bursting.
    if not version:
        current = api.get_microvm_image(imageIdentifier=image)
        version = current.get('latestActiveImageVersion')
        require(isinstance(version, str) and version, "MicroVM image has no active version")
    prepared = api.get_microvm_image_version(imageIdentifier=image, imageVersion=version)
    require(prepared.get('imageVersion') == version and prepared.get('state') == 'SUCCESSFUL'
            and prepared.get('status') == 'ACTIVE', "MicroVM image version is unavailable")
    baselines = prepared.get('resources', [])
    require(len(baselines) == 1, "MicroVM image must declare one memory baseline")
    memory = baselines[0].get('minimumMemoryInMiB')
    disk_by_memory = {2048: 32, 4096: 64, 8192: 128}
    require(memory == resources['ram_mib'] and memory in disk_by_memory
            and memory == resources['vcpu'] * 2048, "MicroVM image CPU or memory differs from the selected offering")
    require(resources['disk_gib'] <= disk_by_memory[memory], "MicroVM image disk capacity is below the selected budget")
    return version


def dispatch(request):
    op = request["operation"]
    if op == "models_list":
        return discover_models(request)
    if op == "verify_account":
        return verify_connection()
    if op == "configure":
        return configure_connection(request)
    if op == "prepare_image":
        return prepare_aws_image(request.get("images"))
    if op == "sandbox_create":
        computer_resources(request)
        template = request.get("template", "")
        backend = os.environ.get("MAGICMTN_AWS_SANDBOX_BACKEND", "microvm")
        require(backend in SANDBOX_BACKENDS, "invalid AWS sandbox backend")
        if backend in NITRO_BACKENDS:
            return managed_nitro(request, backend)
        if isinstance(template, str) and (template.startswith("nitro-eks:") or
                (template.startswith("image:") and backend == "nitro-eks")):
            require(not os.environ.get("MAGICMTN_SANDBOX_SECRET_BINDING"), "secret binding requires a MicroVM")
            return nitro_dispatch(request)
    elif op in ("terminate", "exec", "suspend", "resume", "sandbox_status"):
        identifier = request.get("sandbox", {}).get("provider_id", "")
        if isinstance(identifier, str) and identifier.partition("/")[0] in NITRO_BACKENDS:
            return managed_nitro(request, identifier.partition("/")[0])
        if isinstance(identifier, str) and identifier.startswith("nitro-eks/"):
            return nitro_dispatch(request)
    if op.startswith("deployment_"):
        selected = request.get("spec", {}).get("model", "") if op == "deployment_create" else request.get("resource", {}).get("provider_id", "")
        prefix = "us.openai." if op == "deployment_create" else "bedrock/"
        if isinstance(selected, str) and selected.startswith(prefix):
            return bedrock_selection(request)
        return manage(request)
    if op == "infer":
        if request["target"].startswith("us.openai."):
            return bedrock_infer(request)
        require(not os.environ.get("MAGICMTN_AWS_BEDROCK_ROLE_ARN"), "Bedrock credentials cannot invoke SageMaker")
        endpoint, _ = target(request["target"])
        body = json.dumps(request["body"]).encode()
        require(len(body) <= message_limit(), "inference payload exceeds message limit")
        response = client("sagemaker-runtime").invoke_endpoint(EndpointName=endpoint, ContentType="application/json", Accept="application/json", Body=body)
        stream = response["Body"]
        try:
            raw = stream.read(message_limit() + 1)
        finally:
            stream.close()
        require(len(raw) <= message_limit(), "inference response too large")
        return json.loads(raw)
    if op == "sandbox_create":
        ttl_seconds = request.get("ttl_seconds", 28800)
        require(type(ttl_seconds) is int and ttl_seconds > 0, "invalid sandbox TTL")
        template = request["template"]
        require(isinstance(template, str) and template.startswith(("microvm:", "image:")), "use image:<mapped OCI reference>|<session UUID> or microvm:<image-id-or-arn>[@version]|<session UUID>")
        prefix, contents = template.split(":", 1)
        parts = contents.rsplit("|", 1)
        require(len(parts) == 2, "sandbox template requires a session UUID")
        image, session = parts
        source_image = image
        if prefix == "image":
            require(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9/_.:@-]{0,511}", image), "invalid OCI reference")
            mapping = json.loads(os.environ.get("MAGICMTN_AWS_MICROVM_IMAGES", "{}"))
            require(isinstance(mapping, dict) and isinstance(mapping.get(image), str), "OCI image is not mapped in MAGICMTN_AWS_MICROVM_IMAGES; build the agent MicroVM image first")
            image = mapping[image]
        try:
            session = uuid.UUID(session)
        except (ValueError, AttributeError):
            raise ProviderFailure("invalid session UUID") from None
        require(session.int != 0 and image and len(image) <= 256 and not any(c.isspace() for c in image), "invalid image or session")
        image, sep, version = image.partition("@")
        api = client("lambda-microvms")
        options = {"imageIdentifier": image, "clientToken": str(session),
                   "ingressNetworkConnectors": [f"arn:{api.meta.partition}:lambda:{api.meta.region_name}:aws:network-connector:aws-network-connector:ALL_INGRESS"],
                   "idlePolicy": {"autoResumeEnabled": True, "maxIdleDurationSeconds": 900, "suspendedDurationSeconds": 28800},
                   "maximumDurationInSeconds": min(ttl_seconds, 28800)}
        if sep:
            require(bool(version), "image version required after @")
            options["imageVersion"] = version
        resources = computer_resources(request)
        if resources is not None:
            version = validate_microvm_resources(api, image, version, resources)
            options["imageVersion"] = version
        # Outbound network and runtime IAM role are host policy, not model input.
        if os.environ.get("MAGICMTN_AWS_MICROVM_EGRESS_CONNECTORS"):
            options["egressNetworkConnectors"] = json.loads(os.environ["MAGICMTN_AWS_MICROVM_EGRESS_CONNECTORS"])
        if os.environ.get("MAGICMTN_AWS_MICROVM_EXECUTION_ROLE_ARN"):
            options["executionRoleArn"] = os.environ["MAGICMTN_AWS_MICROVM_EXECUTION_ROLE_ARN"]
        name = os.environ.get("MAGICMTN_SANDBOX_SECRET_BINDING")
        if name:
            bindings = json.loads(os.environ.get("MAGICMTN_AWS_SECRET_BINDINGS", "{}"))
            require(name in bindings and options.get("imageVersion"), "binding requires a configured name and pinned image")
            prepared = api.get_microvm_image_version(imageIdentifier=image, imageVersion=options["imageVersion"])
            require(prepared.get("hooks", {}).get("microvmHooks", {}).get("run") == "ENABLED",
                    "secret binding requires an image with a run hook")
            options["executionRoleArn"] = bindings[name]["role_arn"]
            options["runHookPayload"] = json.dumps({"secret_arn": bindings[name]["secret_arn"]})
        r = api.run_microvm(**options)
        metadata = {"region": api.meta.region_name, "image": image, "source_image": source_image, "session": str(session)}
        if resources is not None:
            metadata["computer_allocation"] = request["allocation"]
            metadata["image_version"] = version
        return {"provider_id": r["microvmId"], "status": r["state"], "create_time_ms": None,
                "metadata": metadata}
    identifier = microvm_id(request)
    api = client("lambda-microvms")
    region = (request["sandbox"].get("metadata") or {}).get("region")
    require(region is None or region == api.meta.region_name, "sandbox belongs to a different AWS region")
    if op == "sandbox_status":
        from botocore.exceptions import ClientError
        try:
            current = api.get_microvm(microvmIdentifier=identifier)
        except ClientError as error:
            if error.response.get("Error", {}).get("Code") == "ResourceNotFoundException":
                return "missing"
            raise
        require(current.get("microvmId") == identifier, "MicroVM identity changed")
        state = current.get("state")
        if state == "TERMINATED":
            return "missing"
        if state == "SUSPENDED":
            return "stopped"
        if state == "RUNNING":
            return "running"
        raise ProviderFailure("MicroVM is not ready", "upstream_unavailable")
    if op in ("terminate", "suspend", "resume"):
        getattr(api, op + "_microvm")(microvmIdentifier=identifier)
        return None
    if op == "exec":
        r = api.get_microvm(microvmIdentifier=identifier)
        require(r["state"] not in ("TERMINATING", "TERMINATED"), "MicroVM has terminated")
        root = endpoint_url(r["endpoint"], identifier, api.meta.region_name)
        token = api.create_microvm_auth_token(microvmIdentifier=identifier, expirationInMinutes=1, allowedPorts=[{"port": 8080}])["authToken"]["X-aws-proxy-auth"]
        body = {k: request[k] for k in ("command", "args", "timeout_ms", "max_output_bytes")}
        req = urllib.request.Request(root + "/exec", data=json.dumps(body).encode(), headers={"Content-Type": "application/json", "X-aws-proxy-auth": token, "X-aws-proxy-port": "8080"})
        opener = urllib.request.build_opener(NoRedirect())
        # Readiness is eventually consistent; retry only the read-only health probe.
        deadline = time.monotonic() + 15
        while True:
            health = urllib.request.Request(root + "/health", headers={"X-aws-proxy-auth": token, "X-aws-proxy-port": "8080"})
            try:
                with opener.open(health, timeout=3) as response:
                    health_body = response.read(4097)
                    require(len(health_body) <= 4096 and json.loads(health_body).get("agent_version") == 1, "image does not contain the MagicMtn agent")
                break
            except urllib.error.HTTPError as error:
                error.close()
                if error.code not in (502, 503, 504) or time.monotonic() >= deadline:
                    raise
            except urllib.error.URLError:
                if time.monotonic() >= deadline:
                    raise
            time.sleep(0.2)
        # Never replay command execution.
        with opener.open(req, timeout=40) as response:
            raw = response.read(128 * 1024 + 1)
            require(len(raw) <= 128 * 1024, "sandbox response too large")
            return json.loads(raw)
    raise ProviderFailure("unsupported operation", "unsupported_operation")


def failure(error, operation):
    """Retain AWS error metadata without forwarding exception or response text."""
    known = {'verify_account', 'configure', 'prepare_image', 'infer', 'sandbox_create',
             'sandbox_status', 'exec', 'terminate', 'suspend', 'resume',
             'deployment_create', 'deployment_start', 'deployment_status', 'deployment_stop', 'deployment_delete'}
    operation = operation if operation in known else 'adapter'
    code, reason = 'upstream_unavailable', 'operation_failed'
    message = 'AWS operation failed; the remote outcome may be unknown'
    action = 'Inspect AWS service health and resource state before retrying; do not replay an uncertain operation.'
    status, delay = None, None
    context = {'operation': operation}
    if isinstance(error, ProviderFailure):
        code = error.code
        message = error.message  # Only provider-authored guidance uses this exception.
        reason = error.reason or {'invalid_request': 'request_invalid', 'unsupported_operation': 'unsupported_operation'}.get(code, 'resource_not_ready')
        status = error.upstream_status
        action = error.action or 'Check the selected AWS backend, configuration, IAM permissions, and resource lifecycle before retrying.'
    elif isinstance(error, ImportError):
        code, reason = 'invalid_request', 'dependency_missing'
        message = 'AWS adapter dependency is unavailable'
        action = 'Install provider-aws/requirements.txt in the Python environment selected by MAGICMTN_AWS_PYTHON.'
    else:
        try:
            from botocore.exceptions import ClientError, NoCredentialsError, PartialCredentialsError, ConnectTimeoutError, ReadTimeoutError, EndpointConnectionError
        except ImportError:
            return failure(ImportError(), operation)
        if isinstance(error, ClientError):
            response = error.response
            metadata = response.get('ResponseMetadata', {})
            candidate = metadata.get('HTTPStatusCode')
            if type(candidate) is int and 100 <= candidate <= 599:
                status = candidate
            aws_code = response.get('Error', {}).get('Code', '')
            if isinstance(aws_code, str) and re.fullmatch(r'[A-Za-z0-9_.-]{1,64}', aws_code):
                context['aws_error_code'] = aws_code
            request_id = metadata.get('RequestId', '')
            if isinstance(request_id, str) and re.fullmatch(r'[A-Za-z0-9_-]{1,128}', request_id):
                context['request_id'] = request_id
            headers = metadata.get('HTTPHeaders', {})
            retry = headers.get('retry-after', '') if isinstance(headers, dict) else ''
            if isinstance(retry, str) and retry.isascii() and retry.isdigit() and len(retry) <= 6 and int(retry) <= 604800:
                delay = int(retry) * 1000
            if status == 429 or aws_code in ('Throttling', 'ThrottlingException', 'TooManyRequestsException', 'RequestLimitExceeded', 'LimitExceededException'):
                reason = 'rate_limited'
                message = 'AWS service capacity or request limit exceeded'
                action = 'Use the supplied retry delay, reduce concurrency, and inspect service quotas; check completion before replaying an operation.'
            elif status in (401, 403) or aws_code in ('AccessDenied', 'AccessDeniedException', 'UnauthorizedOperation', 'InvalidClientTokenId', 'ExpiredToken', 'ExpiredTokenException'):
                reason = 'access_rejected'
                message = 'AWS rejected the credentials or IAM permissions'
                action = 'Check credential expiry, the selected account and region, and IAM trust and service permissions; use the request ID when contacting AWS support.'
            elif status == 404 or aws_code in ('ResourceNotFound', 'ResourceNotFoundException', 'NotFoundException'):
                reason = 'resource_not_found'
                message = 'The requested AWS resource was not found'
                action = 'Verify the resource exists in the selected account and region before retrying.'
            elif aws_code in ('ValidationException', 'ValidationError', 'InvalidParameterValueException'):
                code, reason = 'invalid_request', 'request_invalid'
                message = 'AWS rejected the request configuration'
                action = 'Check service-specific model, image, and resource configuration and use the AWS request ID for investigation.'
            else:
                reason = 'service_rejected'
                message = 'AWS service rejected the operation'
                action = 'Inspect the AWS error code, upstream status, and request ID; verify resource state before retrying.'
        elif isinstance(error, (NoCredentialsError, PartialCredentialsError)):
            reason = 'credentials_unavailable'
            message = 'AWS credentials are unavailable or incomplete'
            action = 'Supply the declared provider credentials or configure the AWS SDK credential chain.'
        elif isinstance(error, (TimeoutError, ConnectTimeoutError, ReadTimeoutError)):
            reason = 'operation_timeout'
            message = 'AWS transport timed out; the remote outcome may be unknown'
            action = 'Check connectivity and inspect resource state before retrying.'
        elif isinstance(error, EndpointConnectionError):
            reason = 'transport_failed'
            message = 'The AWS endpoint could not be reached'
            action = 'Check the region, service availability, and network access before retrying.'
        elif isinstance(error, urllib.error.HTTPError):
            status = error.code if type(error.code) is int and 100 <= error.code <= 599 else None
            reason = 'http_rejected'
            message = 'The AWS resource transport rejected the request'
            action = 'Check upstream status, scoped resource permissions, and endpoint health before retrying.'
        elif isinstance(error, urllib.error.URLError):
            reason = 'transport_failed'
            message = 'The AWS resource transport failed; the remote outcome may be unknown'
            action = 'Check connectivity and resource completion before retrying.'
    region = os.environ.get('MAGICMTN_AWS_REGION') or os.environ.get('AWS_REGION') or os.environ.get('AWS_DEFAULT_REGION')
    if isinstance(region, str) and re.fullmatch(r'[a-z]{2}(?:-[a-z0-9]+){1,4}-[0-9]', region):
        context['region'] = region
    return {'failure': {'error': {'code': code, 'retryable': False, 'message': message},
                        'diagnostics': {'reason': reason, 'upstream_status': status, 'retry_after_ms': delay,
                                        'action': action, 'context': context}}}


def main():
    global CREDENTIAL
    request = {}
    try:
        raw = sys.stdin.buffer.read(message_limit() + 1)
        require(len(raw) <= message_limit(), "adapter request exceeds message limit")
        payload = json.loads(raw)
        request, CREDENTIAL = payload
        require(CREDENTIAL is None or (isinstance(CREDENTIAL, dict)
                and set(CREDENTIAL) == {"AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY"}
                and all(isinstance(value, str) and value for value in CREDENTIAL.values())),
                "invalid AWS credential bundle")
        result = {'ok': dispatch(request)}
    except Exception as error:
        result = failure(error, request.get('operation') if isinstance(request, dict) else None)
    sys.stdout.write(json.dumps(result))


if __name__ == "__main__":
    main()
