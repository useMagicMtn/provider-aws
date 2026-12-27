# Nitro Sandboxes on ECS and EC2

Choose one backend for your AWS provider connection. Both use infrastructure in your account, trust the parent instance and isolate each workload from its peers. Setup inspects existing resources. Creating a computer starts a task or guest and can incur AWS charges.

Install the [AWS provider](README.md#install) and prepare the credential file described in [Configure](README.md#configure). Use `magic images list --format json` to find the Canonical digest for your target architecture. Replace the sample IDs, ARNs and digests below with values from your account.

## ECS Managed Instances

Use `nitro-ecs` when ECS should place the tasks. Each computer uses one [isolated ECS task](https://docs.aws.amazon.com/AmazonECS/latest/developerguide/ict-getting-started.html). The provider host needs Boto3 with the ECS Nitro service model from [requirements.txt](requirements.txt). The provider starts the task, checks ownership and isolation before use, runs commands over ECS Exec, and stops the task on termination.

1. Select an ECS cluster with an active Managed Instances capacity provider whose instance launch template enables `nitroEnclavesEnabled`. Choose private subnets and security groups in the cluster VPC. Allow the required ECR, S3 and Systems Manager Messages traffic through private endpoints or approved egress. Tasks use `awsvpc` with public IP assignment disabled.
2. Publish your [prepared image](USAGE.md#prepare-canonical-images) to ECR in the same account and region. Include Python 3 and the root-owned [command agent](sandbox/agent.py) at `/opt/magicmtn-agent.py`. Make `/computer` and `/home/sandbox` writable by UID and GID 1000. Keep the interpreter and agent read-only to this user. Leave the image entry point empty so ECS can run the lifetime command.
3. Edit the [task definition example](examples/nitro-ecs-task.json) for your role ARNs, image digest, architecture, CPU and memory. Register it with `aws ecs register-task-definition --cli-input-json file://examples/nitro-ecs-task.json` and save the full revision ARN. Use one essential `sandbox` container, user `1000:1000`, a writable root filesystem, and `ISOLATED_SANDBOX` isolation. The example allocates 2 vCPUs and 4 GiB RAM. [ECS provides 20 GiB of ephemeral storage](https://docs.aws.amazon.com/AmazonECS/latest/developerguide/ict-overview.html) shared with the image layers.
4. Install the [Session Manager plugin](https://docs.aws.amazon.com/systems-manager/latest/userguide/session-manager-working-with-install-plugin.html) on the provider host. Use a current version with support for reading session data from the environment. Allow the host to reach ECS and the regional `ssmmessages` endpoint.

Use separate roles for the provider, task execution and the workload. Scope the provider's permissions to `sts:GetCallerIdentity`, `ecr:DescribeImages`, `ecs:DescribeClusters`, `ecs:DescribeCapacityProviders`, `ecs:DescribeTaskDefinition`, `ecs:RunTask`, `ecs:TagResource`, `ecs:DescribeTasks`, `ecs:ExecuteCommand` and `ecs:StopTask`. Restrict `iam:PassRole` to the two task roles and the ECS tasks service. Give the execution role permission to pull from the prepared ECR repository.

The workload can access its task role through ECS task metadata. Grant it only the [ECS Exec channel permissions](https://docs.aws.amazon.com/AmazonECS/latest/developerguide/ecs-exec.html) and any explicitly approved workload privileges. ECS Exec starts the agent as root. It drops privileges before reading a command. The provider submits a fixed agent command to ECS and sends arguments over the session stream. Treat session logs as sensitive.

```sh
magic provider configure aws --secret-file ./aws-credentials.json \
  --option region=us-east-2 \
  --option sandbox_backend=nitro-ecs \
  --option sandbox_platform=linux/amd64 \
  --option nitro_ecs_cluster=agent-sandboxes \
  --option nitro_ecs_capacity_provider=isolated-pool \
  --option nitro_ecs_task_definition=arn:aws:ecs:us-east-2:123456789012:task-definition/magicmtn-sandbox:7 \
  --option nitro_ecs_subnets=subnet-0123456789abcdef0,subnet-0123456789abcdef1 \
  --option nitro_ecs_security_groups=sg-0123456789abcdef0 \
  --option 'nitro_images={"ghcr.io/usemagicmtn/canonical@sha256:YOUR_AMD64_DIGEST":"123456789012.dkr.ecr.us-east-2.amazonaws.com/prepared/canonical@sha256:YOUR_ECR_DIGEST"}'
```

The requested image, CPU and RAM must match the pinned revision. Use a separate connection for another task definition. Terminate computers before retiring the corresponding revision or cluster.

## EC2 with Firecracker

Use `nitro-ec2` to run the provider host and the Firecracker worker on the same EC2 instance. One instance hosts multiple sandboxes. The worker starts Firecracker directly in Nitro direct mode with CPU overcommit, a private writable ext4 root disk and a vsock command channel. Guests have no network interface. Use this configuration for commands that can run with the files and tools already in the guest.

### Prepare the parent

Follow the [EC2 parent preparation guide](https://docs.aws.amazon.com/AWSEC2/latest/UserGuide/nitro-sandboxes-run-firecracker.html) and [Firecracker Nitro setup](https://github.com/firecracker-microvm/firecracker/blob/main/docs/nitro-sandboxes/getting-started.md). Enable Nitro Enclaves on a supported instance. Use a kernel with the Nitro Sandboxes driver, reserve memory with `nitro_enclaves.mempool` at boot and size the pool and PCIe slots for concurrent guests. Install a Nitro-capable `firecracker` binary in `/usr/local/bin`, `resize2fs` and Python 3. Give the provider `sts:GetCallerIdentity` and `ec2:DescribeInstances`. The worker reads the parent identity through IMDSv2.

Run the following from the provider assets directory on the parent. The example assumes the `ne` group has read/write access to `/dev/nitro_enclaves`. Set `PROVIDER_USER` to the service account running the MagicMtn provider. Only trusted provider processes should have access to the control socket.

```sh
PROVIDER_USER=magicmtn
sudo useradd --system --user-group --no-create-home magicmtn-nitro
sudo usermod -aG magicmtn-nitro "$PROVIDER_USER"
sudo install -d -m 0755 /opt/magicmtn-nitro/images
sudo install -m 0644 sandbox/firecracker_host.py /opt/magicmtn-nitro/
sudo install -m 0644 sandbox/magicmtn-nitro.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now magicmtn-nitro.service
```

Restart the provider host process to pick up the group membership. The worker accepts requests at `/run/magicmtn-nitro/worker.sock`. Reserve space for guest disks in `/var/lib/magicmtn-nitro`. Stopping or restarting the worker terminates all guests on that parent. Stopping just the provider leaves the worker managing their deadlines.

### Install a guest bundle

Prepare a directory `./guest` with a matching EFI-bootable `kernel` and an unmounted `rootfs.ext4` made from your trusted source image. Use the [Firecracker guest kernel requirements](https://github.com/firecracker-microvm/firecracker/blob/main/docs/nitro-sandboxes/getting-started.md#guest-kernel), with PCI, virtio block, virtio vsock and ext4 available at boot. The root disk must fit within the selected disk budget. Include systemd, `/usr/bin/python3`, the Canonical runtime, and a user with UID and GID 1000. With the filesystem mounted at `/mnt/guest`, install the command agent and enable its service.

```sh
sudo install -d -m 0755 /mnt/guest/opt
sudo install -d -o 1000 -g 1000 /mnt/guest/computer
sudo install -m 0644 sandbox/agent.py /mnt/guest/opt/magicmtn-agent.py
sudo install -m 0644 sandbox/magicmtn-vsock.service /mnt/guest/etc/systemd/system/
sudo systemctl --root=/mnt/guest enable magicmtn-vsock.service
sudo umount /mnt/guest
```

Compute the bundle digest after unmounting. It covers the architecture, kernel and root filesystem. Install the files under the digest, keeping the directory and files owned by root. The worker verifies the digest before every new launch.

```sh
bundle=$(python3 -I sandbox/firecracker_host.py --digest ./guest --platform linux/amd64)
directory="/opt/magicmtn-nitro/images/${bundle#sha256:}"
sudo install -d -m 0755 "$directory"
sudo install -m 0444 ./guest/kernel ./guest/rootfs.ext4 "$directory/"
printf '%s\n' "$bundle"
```

Set `YOUR_BUNDLE_DIGEST` to the hexadecimal portion of the printed digest. For Graviton, use `linux/arm64` consistently for the source, guest, bundle digest and provider.

```sh
magic provider configure aws --secret-file ./aws-credentials.json \
  --option region=us-east-2 \
  --option sandbox_backend=nitro-ec2 \
  --option sandbox_platform=linux/amd64 \
  --option nitro_ec2_instance=i-0123456789abcdef0 \
  --option 'firecracker_images={"ghcr.io/usemagicmtn/canonical@sha256:YOUR_AMD64_DIGEST":"sha256:YOUR_BUNDLE_DIGEST"}'
```

## Run a computer

```sh
magic images prepare canonical --provider aws
sandbox_id=$(magic computer new --provider aws --image canonical --vcpu 2 --ram 4 --disk 20)
magic computer exec "$sandbox_id" -- /bin/echo hello
magic computer terminate "$sandbox_id" --yes
```

Preparation verifies the pinned ECR image and task revision or the local kernel and disk bundle. The provider reports `running` when the ECS Exec agent or guest command channel is ready. Execution waits up to 16 seconds for startup. Cold capacity can take longer. A readiness error means the workload command was never submitted. After a transport timeout, check the outcome before resubmitting. The provider sends a command at most once per request.

Both backends honor the [sandbox lifetime](USAGE.md#sandbox-lifetime) requested by the host. On ECS the essential container exits at its deadline. On EC2 the worker stops the process and removes its private disk. Use explicit termination to release capacity early. The cluster and parent infrastructure have their own lifecycle and billing.
