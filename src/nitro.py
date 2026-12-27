"""Shared Nitro lifetime policy and lifecycle checks for ECS and EC2."""

NITRO_BACKENDS = ("nitro-ecs", "nitro-ec2")
SANDBOX_BACKENDS = ("microvm", "nitro-eks", *NITRO_BACKENDS)
# The standard host allows the command timeout plus 30 seconds. Leave
# 10 seconds for the transport and the remaining margin for process startup.
NITRO_READY_SECONDS = 16


def nitro_ttl(request):
    # The SDK uses u32 seconds. Eight hours is the fallback for callers that omit it.
    ttl = request.get("ttl_seconds", 8 * 60 * 60)
    require(type(ttl) is int and 0 < ttl < 2**32, "invalid Nitro sandbox TTL")
    return ttl


def image_setting(backend):
    if backend == "microvm":
        return "MAGICMTN_AWS_MICROVM_IMAGES"
    if backend == "nitro-ec2":
        return "MAGICMTN_AWS_FIRECRACKER_IMAGES"
    return "MAGICMTN_AWS_NITRO_IMAGES"


def nitro_backend(backend, account):
    platform = os.environ.get("MAGICMTN_AWS_SANDBOX_PLATFORM", "linux/amd64")
    require(platform in ("linux/amd64", "linux/arm64"), "unsupported Nitro platform")
    adapter = {"nitro-ecs": NitroEcs, "nitro-ec2": NitroEc2}[backend]
    return adapter(account, aws_region(), platform)


def nitro_command(request):
    return {key: request[key] for key in ("command", "args", "timeout_ms", "max_output_bytes")}


def managed_nitro(request, backend):
    ready_by = time.monotonic() + NITRO_READY_SECONDS
    op = request["operation"]
    if op in ("suspend", "resume"):
        raise ProviderFailure("Nitro sandboxes do not support suspension", "unsupported_operation")
    if op == "sandbox_create":
        require(not os.environ.get("MAGICMTN_SANDBOX_SECRET_BINDING"), "secret binding requires a MicroVM")
        template = request.get("template", "")
        require(isinstance(template, str) and template.startswith(("image:", backend + ":")),
                "expected an image for the configured Nitro backend")
        source, _, session = template.split(":", 1)[1].rpartition("|")
        session = nitro_session(session)
        images = image_mapping(os.environ.get(image_setting(backend), "{}"))
        require(source in images and re.fullmatch(r"[^|]+@sha256:[0-9a-f]{64}", source),
                "configure a prepared Nitro image for the requested OCI digest")
        ttl = nitro_ttl(request)
        resources = computer_resources(request)
        api = nitro_backend(backend, caller_account())
        artifact = images[source]
        identifier = api.create(artifact, session, ttl, resources)
        metadata = {"backend": backend, "region": api.region, "image": artifact, "session": session}
        if resources:
            metadata.update(computer_resources=resources, computer_allocation=request["allocation"])
        return {"provider_id": f"{api.scope}/{session}/{identifier}", "status": "PENDING",
                "create_time_ms": None, "metadata": metadata}

    api = nitro_backend(backend, caller_account())
    sandbox = request["sandbox"]
    parts = sandbox["provider_id"].rsplit("/", 2)
    require(len(parts) == 3, "invalid Nitro sandbox identity")
    scope, session, identifier = parts
    require(scope == api.scope and nitro_session(session) == session
            and re.fullmatch("[0-9a-f]{32}", identifier), "invalid Nitro sandbox identity")
    metadata = sandbox.get("metadata") or {}
    for key, value in (("backend", backend), ("session", session), ("region", api.region)):
        require(metadata.get(key, value) == value, "Nitro sandbox identity changed")
    if op == "sandbox_status":
        return api.status(session, identifier)
    if op == "terminate":
        return api.terminate(session, identifier)
    if op == "exec":
        body = nitro_command(request)
        result = api.execute(session, identifier, body, ready_by)
        return nitro_result(result, body["max_output_bytes"])
    raise ProviderFailure("unsupported Nitro operation", "unsupported_operation")
