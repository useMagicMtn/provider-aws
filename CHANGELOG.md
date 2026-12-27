# Changelog

## [0.6.0](https://github.com/useMagicMtn/provider-aws/releases/tag/v0.6.0) – 2026-12-27

- Run Nitro Sandboxes on ECS Managed Instances with a pinned ECR image or directly on EC2 with Firecracker.
- Honor sandbox lifetimes longer than eight hours on EKS, ECS, and EC2, including the standalone server's default of 24 hours.
- Load workload secrets from AWS Secrets Manager into Lambda MicroVMs using named bindings.
- Run sandbox commands in `/computer` so files persist across commands in the same sandbox.
- Update the provider host to Boto3 1.43.127 or later in the 1.43 series for ECS Nitro support.

## [0.5.1](https://github.com/useMagicMtn/provider-aws/releases/tag/v0.5.1) – 2026-12-16

- Build and run host tests from a standalone checkout with the published MagicMtn SDK and provider framework 0.1.0.
- Select AWS sandbox resources and receive an error before launch when a requested network policy is unsupported.
- Respect host-configured message budgets for inference.
