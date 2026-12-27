<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset=".github/assets/logo-dark.svg">
    <img src=".github/assets/logo-light.svg" alt="MagicMtn logo" width="180" height="180">
  </picture>
</p>

<p align="center">
  <a href="LICENSE"><img src="https://img.shields.io/github/license/useMagicMtn/provider-aws" alt="Apache 2.0 license"></a>
  <a href="https://app.codecov.io/gh/useMagicMtn/provider-aws"><img src="https://codecov.io/gh/useMagicMtn/provider-aws/branch/main/graph/badge.svg" alt="Code coverage"></a>
</p>

<p align="center"><a href="https://magicmtn.ai/registry/aws">View in the Provider Registry</a> &nbsp;•&nbsp; <a href="CONTRIBUTING.md">Contributing</a></p>

# AWS provider for MagicMtn

Use AWS with MagicMtn for Bedrock chat and function tools, SageMaker chat and endpoint management, and isolated sandboxes on Lambda MicroVMs, ECS Managed Instances, EC2 with Firecracker, or EKS.

## Install

```sh
magic provider install aws
```

## Configure

Start your standalone MagicMtn server. Save your access-key pair in `aws-credentials.json`:

```json
{
  "AWS_ACCESS_KEY_ID": "YOUR_ACCESS_KEY_ID",
  "AWS_SECRET_ACCESS_KEY": "YOUR_SECRET_ACCESS_KEY"
}
```

```sh
magic provider configure aws --secret-file ./aws-credentials.json --option region=us-east-2
```

For Bedrock, add `--option bedrock_role_arn=ROLE_ARN` to select the invocation role. See the [setup options](USAGE.md#sdk-connection-setup) and [model selection](USAGE.md#bedrock).

| Service                    | How to use it                                                                                                                                                                                                 |
| -------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Amazon Bedrock             | Set provider `aws`, task `chat`, and a `us.openai.*` inference profile. See the [Bedrock request example](USAGE.md#bedrock) and [IAM permissions](USAGE.md#permissions-and-failures).                         |
| Amazon SageMaker           | Invoke a chat endpoint or manage real-time and CPU serverless deployments with the `deployment` CLI. See [endpoint setup](USAGE.md#sagemaker) and the [deployment walkthrough](USAGE.md#sagemaker-lifecycle). |
| AWS Lambda MicroVMs        | Build an image with the included command agent and map the OCI reference to the MicroVM image. Follow the [MicroVM setup](USAGE.md#lambda-microvms).                                                          |
| AWS Nitro Sandboxes on ECS | Select `nitro-ecs` to launch isolated tasks from a pinned ECR image on [ECS Managed Instances](NITRO.md#ecs-managed-instances).                                                                               |
| AWS Nitro Sandboxes on EC2 | Select `nitro-ec2` to run [Firecracker on an EC2 parent](NITRO.md#ec2-with-firecracker) with a private disk per sandbox.                                                                                      |
| AWS Nitro Sandboxes on EKS | Select the `nitro-eks` backend and an EKS cluster with the isolated sandbox runtime class. Follow the [Nitro EKS setup](USAGE.md#nitro-sandboxes-on-eks).                                                     |

Prepare Canonical for your configured Lambda MicroVM or Nitro backend with `magic images prepare canonical --provider aws`. Preparation validates and pins an existing AWS image built from that Canonical digest. Follow the [prepared-image setup](USAGE.md#prepare-canonical-images) to register the image mapping. 

## Computer offerings

Nitro EKS and EC2 with Firecracker support these Linux CPU/RAM configurations with disk budgets from 5 to 100 GiB.

| vCPU | RAM   |
| ---- | ----- |
| 1    | 1 GiB |
| 1    | 2 GiB |
| 2    | 4 GiB |
| 2    | 8 GiB |
| 4    | 8 GiB |

With a prepared Canonical image, create and use a Nitro computer.

```sh
sandbox_id=$(magic computer new --provider aws --image canonical --vcpu 2 --ram 4 --disk 20)
magic computer exec "$sandbox_id" -- /bin/echo hello
magic computer terminate "$sandbox_id" --yes
```

ECS uses the CPU and memory in the pinned task definition and a fixed 20 GiB disk. EC2 uses a writable copy of the prepared guest filesystem. EKS applies CPU, memory, and disk budgets through Kubernetes resource requests and limits.

Lambda MicroVMs use the baseline configured in their prepared image. Resource-selected creation checks that the image matches the elected CPU and RAM and can satisfy the disk budget before launching.

| vCPU | Image baseline RAM | Disk capacity |
| ---- | ------------------ | ------------- |
| 1    | 2 GiB              | 32 GiB        |
| 2    | 4 GiB              | 64 GiB        |
| 4    | 8 GiB              | 128 GiB       |

MagicMtn applies its 100 GiB ceiling to selected disk budgets. Lambda retains its native sparse disk capacity and compute bursting. Choose a matching prepared image and resource flags, such as `--vcpu 1 --ram 2 --disk 10`. The default 1 vCPU / 1 GiB selection is available through Nitro EKS.

See [CONTRIBUTING.md](CONTRIBUTING.md) for development, testing, and packaging.

## License

[Apache License 2.0](LICENSE).
