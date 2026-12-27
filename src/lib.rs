//! AWS provider using an embedded adapter to the official Boto3 SDK.
use anyhow::{Context, Result, bail, ensure};
use magicmtn_sdk::plugin::{
    Capabilities, CredentialSpec, CredentialValues, ErrorCode, ProviderDiagnostics, ProviderError,
    ProviderFailure,
};
use magicmtn_sdk::{
    BoxFuture, ExecResult, InferenceBackend, InferenceDeployment, InferenceDeploymentBackend,
    InferenceDeploymentRef, InferenceDeploymentSpec, InferenceRequest, InferenceResponse,
    ProviderSandbox, SandboxBackend, SandboxState, ScpDirection,
};
use serde_json::{Value, json};
use std::{path::Path, process::Stdio, sync::Arc, time::Duration};
use tokio::{
    io::{AsyncReadExt, AsyncWriteExt},
    process::Command,
};

mod inference;
mod setup;
pub use setup::setup_spec;
pub const VERSION: &str = env!("CARGO_PKG_VERSION");
const ADAPTER: &str = concat!(
    include_str!("nitro_eks.py"),
    "\n",
    include_str!("nitro.py"),
    "\n",
    include_str!("nitro_ecs.py"),
    "\n",
    include_str!("nitro_ec2.py"),
    "\n",
    include_str!("setup.py"),
    "\n",
    include_str!("aws_bridge.py")
);

/// Backend-specific image, task and host constraints are checked before launch.
pub fn computer_offerings() -> Vec<magicmtn_sdk::computer::ComputerOffering> {
    use magicmtn_sdk::computer::{ComputerOffering, OperatingSystem};
    [(1, 1), (1, 2), (2, 4), (2, 8), (4, 8)]
        .into_iter()
        .map(|(vcpu, ram_gib)| ComputerOffering {
            id: format!("linux-{vcpu}cpu-{ram_gib}gib"),
            os: OperatingSystem::Linux,
            vcpu,
            ram_mib: ram_gib * 1024,
            min_disk_gib: 5,
            max_disk_gib: 100,
        })
        .collect()
}

pub fn capabilities() -> Capabilities {
    use magicmtn_sdk::plugin::{InferenceDeploymentOperation as D, SandboxOperation as S};
    let mut result = Capabilities::inference(vec!["chat".into()]);
    result.setup = Some(setup_spec());
    result.inference_model_discovery = true;
    if !cfg!(feature = "bedrock-only") {
        result.inference_deployment_operations =
            vec![D::Create, D::Start, D::Status, D::Stop, D::Delete];
        result.computer_offerings = computer_offerings();
        result.egress = true;
        result.sandbox_operations = vec![
            S::PrepareImage,
            S::Create,
            S::Status,
            S::Terminate,
            S::Exec,
            S::ExecBounded,
        ];
    }
    result
}
#[derive(Clone, Debug)]
pub struct AwsProvider {
    python: String,
    credential: Option<Arc<CredentialValues>>,
}
impl AwsProvider {
    pub fn new(python: impl Into<String>) -> Self {
        Self {
            python: python.into(),
            credential: None,
        }
    }
    pub fn from_env() -> Self {
        Self::new(std::env::var("MAGICMTN_AWS_PYTHON").unwrap_or_else(|_| "python3".into()))
    }
    pub fn credential_spec() -> CredentialSpec {
        CredentialSpec {
            fields: vec!["AWS_ACCESS_KEY_ID".into(), "AWS_SECRET_ACCESS_KEY".into()],
        }
    }
    pub fn with_credential(mut self, credential: CredentialValues) -> Result<Self> {
        Self::credential_spec().check_values(&credential)?;
        self.credential = Some(Arc::new(credential));
        Ok(self)
    }
    pub async fn verify_account(&self) -> Result<String> {
        ensure!(self.credential.is_some(), "AWS credentials are required");
        let result = self.call(json!({"operation":"verify_account"})).await?;
        let account = result.as_str().context("invalid AWS account identity")?;
        ensure!(
            account.len() == 12 && account.bytes().all(|b| b.is_ascii_digit()),
            "invalid AWS account identity"
        );
        Ok(account.to_owned())
    }
    async fn call(&self, request: Value) -> Result<Value> {
        let operation = request
            .get("operation")
            .and_then(Value::as_str)
            .filter(|value| {
                [
                    "verify_account",
                    "configure",
                    "prepare_image",
                    "infer",
                    "models_list",
                    "sandbox_create",
                    "sandbox_status",
                    "exec",
                    "terminate",
                    "suspend",
                    "resume",
                    "deployment_create",
                    "deployment_start",
                    "deployment_status",
                    "deployment_stop",
                    "deployment_delete",
                ]
                .contains(value)
            })
            .unwrap_or("adapter")
            .to_owned();
        self.call_inner(request).await.map_err(|error| {
            if error.downcast_ref::<ProviderFailure>().is_some() { return error; }
            let timeout = error.downcast_ref::<tokio::time::error::Elapsed>().is_some();
            diagnostic(ErrorCode::UpstreamUnavailable, if timeout { "AWS adapter timed out; remote outcome may be unknown" } else { "AWS adapter failed before returning a valid response" }, if timeout { "adapter_timeout" } else { "adapter_failed" }, "Check the configured Python runtime and Boto3 installation, and inspect resource state before retrying.", Some(&operation))
        })
    }
    async fn call_inner(&self, request: Value) -> Result<Value> {
        let limit = magicmtn_sdk::plugin::rpc::MessageLimit::from_env()?.bytes();
        let mut child = Command::new(&self.python)
            .env(
                magicmtn_sdk::plugin::rpc::MAX_MESSAGE_BYTES_ENV,
                limit.to_string(),
            )
            .args(["-c", ADAPTER])
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .stderr(Stdio::null())
            .kill_on_drop(true)
            .spawn()
            .context("set MAGICMTN_AWS_PYTHON to Python with Boto3 installed")?;
        let mut input = child.stdin.take().context("adapter stdin missing")?;
        let output = child.stdout.take().context("adapter stdout missing")?;
        let timeout = if request["operation"] == "models_list" {
            25
        } else {
            100
        };
        tokio::time::timeout(Duration::from_secs(timeout), async {
            let payload = zeroize::Zeroizing::new(serde_json::to_vec(&(
                &request,
                self.credential.as_deref(),
            ))?);
            ensure!(
                payload.len() as u64 <= limit,
                "adapter request exceeds message limit"
            );
            input.write_all(&payload).await?;
            drop(payload);
            drop(input);
            let mut bytes = Vec::new();
            output.take(limit + 1).read_to_end(&mut bytes).await?;
            ensure!(
                bytes.len() as u64 <= limit,
                "AWS adapter response too large"
            );
            ensure!(
                child.wait().await?.success(),
                "AWS adapter failed; check Python and Boto3 installation"
            );
            let value: Value =
                serde_json::from_slice(&bytes).context("invalid AWS adapter response")?;
            if let Some(failure) = value.get("failure") {
                let failure: ProviderFailure = serde_json::from_value(failure.clone())?;
                failure.validate()?;
                return Err(failure.into());
            }
            value
                .get("ok")
                .cloned()
                .context("invalid AWS adapter response envelope")
        })
        .await
        .context("AWS operation timed out; outcome may be unknown, reconcile before retrying")?
    }
    async fn deployment(
        &self,
        operation: &str,
        resource: &InferenceDeploymentRef,
    ) -> Result<InferenceDeployment> {
        Ok(serde_json::from_value(
            self.call(json!({"operation":operation,"resource":resource}))
                .await?,
        )?)
    }
    pub async fn suspend(&self, sandbox: &ProviderSandbox) -> Result<()> {
        self.call(json!({"operation":"suspend","sandbox":sandbox}))
            .await?;
        Ok(())
    }
    pub async fn resume(&self, sandbox: &ProviderSandbox) -> Result<()> {
        self.call(json!({"operation":"resume","sandbox":sandbox}))
            .await?;
        Ok(())
    }
}
impl SandboxBackend for AwsProvider {
    fn prepare_image<'a>(
        &'a self,
        images: &'a std::collections::BTreeMap<String, magicmtn_sdk::image_registry::Image>,
    ) -> BoxFuture<'a, magicmtn_sdk::image_registry::PreparedImage> {
        Box::pin(async move {
            Ok(serde_json::from_value(
                self.call(json!({"operation":"prepare_image", "images":images}))
                    .await?,
            )?)
        })
    }
    fn status<'a>(&'a self, sandbox: &'a ProviderSandbox) -> BoxFuture<'a, SandboxState> {
        Box::pin(async move {
            Ok(serde_json::from_value(
                self.call(json!({"operation":"sandbox_status", "sandbox":sandbox}))
                    .await?,
            )?)
        })
    }

    fn create<'a>(
        &'a self,
        template: &'a str,
        egress: &'a magicmtn_sdk::computer::EgressPolicy,
    ) -> BoxFuture<'a, ProviderSandbox> {
        if !matches!(egress, magicmtn_sdk::computer::EgressPolicy::Unrestricted) {
            return Box::pin(async {
                anyhow::bail!("this provider cannot enforce restricted egress")
            });
        }
        Box::pin(async move {
            Ok(serde_json::from_value(
                self.call(json!({"operation":"sandbox_create","template":template}))
                    .await?,
            )?)
        })
    }
    fn create_with_ttl<'a>(
        &'a self,
        template: &'a str,
        ttl_seconds: u32,
        egress: &'a magicmtn_sdk::computer::EgressPolicy,
    ) -> BoxFuture<'a, ProviderSandbox> {
        if !matches!(egress, magicmtn_sdk::computer::EgressPolicy::Unrestricted) {
            return Box::pin(async {
                anyhow::bail!("this provider cannot enforce restricted egress")
            });
        }
        Box::pin(async move {
            ensure!(ttl_seconds > 0, "invalid AWS sandbox TTL");
            Ok(serde_json::from_value(self.call(json!({"operation":"sandbox_create","template":template,"ttl_seconds":ttl_seconds})).await?)?)
        })
    }
    fn create_computer<'a>(
        &'a self,
        template: &'a str,
        ttl_seconds: u32,
        allocation: &'a magicmtn_sdk::computer::ComputerAllocation,
        egress: &'a magicmtn_sdk::computer::EgressPolicy,
    ) -> BoxFuture<'a, ProviderSandbox> {
        if !matches!(egress, magicmtn_sdk::computer::EgressPolicy::Unrestricted) {
            return Box::pin(async {
                anyhow::bail!("this provider cannot enforce restricted egress")
            });
        }
        Box::pin(async move {
            let shape = computer_offerings()
                .into_iter()
                .find(|o| o.supports(allocation))
                .ok_or_else(|| {
                    diagnostic(
                        ErrorCode::InvalidRequest,
                        "unsupported AWS computer allocation",
                        "sandbox_allocation_invalid",
                        "Select an advertised offering and a disk budget from 5 to 100 GiB.",
                        Some("sandbox_create"),
                    )
                })?;
            ensure!(ttl_seconds > 0, "invalid AWS sandbox TTL");
            Ok(serde_json::from_value(self.call(json!({"operation":"sandbox_create","template":template,"ttl_seconds":ttl_seconds,
                "allocation":allocation,"resources":{"vcpu":shape.vcpu,"ram_mib":shape.ram_mib,"disk_gib":allocation.disk_gib}})).await?)?)
        })
    }
    fn terminate<'a>(&'a self, sandbox: &'a ProviderSandbox) -> BoxFuture<'a, ()> {
        Box::pin(async move {
            self.call(json!({"operation":"terminate","sandbox":sandbox}))
                .await?;
            Ok(())
        })
    }
    fn exec<'a>(
        &'a self,
        sandbox: &'a ProviderSandbox,
        command: &'a str,
        args: &'a [String],
    ) -> BoxFuture<'a, String> {
        Box::pin(async move {
            let r = self
                .exec_bounded(sandbox, command, args, 30_000, 16_384)
                .await?;
            ensure!(!r.timed_out, "AWS sandbox command timed out");
            ensure!(
                r.exit_code == Some(0),
                "AWS sandbox command exited with {:?}",
                r.exit_code
            );
            Ok(r.stdout)
        })
    }
    fn exec_bounded<'a>(
        &'a self,
        sandbox: &'a ProviderSandbox,
        command: &'a str,
        args: &'a [String],
        timeout_ms: u64,
        max_output_bytes: usize,
    ) -> BoxFuture<'a, ExecResult> {
        Box::pin(async move {
            ensure!(
                (1..=30_000).contains(&timeout_ms) && (1..=16_384).contains(&max_output_bytes),
                "invalid exec limits"
            );
            ensure!(
                !command.is_empty() && command.len() <= 256 && !command.contains('\0'),
                "invalid program"
            );
            ensure!(
                args.len() <= 32 && args.iter().all(|a| a.len() <= 2048 && !a.contains('\0')),
                "invalid arguments"
            );
            Ok(serde_json::from_value(self.call(json!({"operation":"exec","sandbox":sandbox,"command":command,"args":args,"timeout_ms":timeout_ms,"max_output_bytes":max_output_bytes})).await?)?)
        })
    }
    fn ssh<'a>(&'a self, _: &'a ProviderSandbox) -> BoxFuture<'a, ()> {
        Box::pin(async {
            bail!("interactive SSH is unsupported; MicroVMs use authenticated HTTPS")
        })
    }
    fn scp<'a>(
        &'a self,
        _: &'a ProviderSandbox,
        _: &'a Path,
        _: &'a Path,
        _: ScpDirection,
    ) -> BoxFuture<'a, ()> {
        Box::pin(async { bail!("SCP is unsupported") })
    }
}
impl InferenceDeploymentBackend for AwsProvider {
    fn create<'a>(
        &'a self,
        spec: &'a InferenceDeploymentSpec,
    ) -> BoxFuture<'a, InferenceDeployment> {
        Box::pin(async move {
            Ok(serde_json::from_value(
                self.call(json!({"operation":"deployment_create","spec":spec}))
                    .await?,
            )?)
        })
    }
    fn start<'a>(&'a self, r: &'a InferenceDeploymentRef) -> BoxFuture<'a, InferenceDeployment> {
        Box::pin(async move { self.deployment("deployment_start", r).await })
    }
    fn status<'a>(&'a self, r: &'a InferenceDeploymentRef) -> BoxFuture<'a, InferenceDeployment> {
        Box::pin(async move { self.deployment("deployment_status", r).await })
    }
    fn stop<'a>(&'a self, r: &'a InferenceDeploymentRef) -> BoxFuture<'a, InferenceDeployment> {
        Box::pin(async move { self.deployment("deployment_stop", r).await })
    }
    fn delete<'a>(&'a self, r: &'a InferenceDeploymentRef) -> BoxFuture<'a, ()> {
        Box::pin(async move {
            self.call(json!({"operation":"deployment_delete","resource":r}))
                .await?;
            Ok(())
        })
    }
}
impl InferenceBackend for AwsProvider {
    fn list_models(&self) -> BoxFuture<'_, Vec<magicmtn_sdk::plugin::DiscoveredModel>> {
        Box::pin(async move {
            let raw = self
                .call(
                    json!({"operation":"models_list", "bedrock_only":cfg!(feature="bedrock-only")}),
                )
                .await?;
            let models: Vec<magicmtn_sdk::plugin::DiscoveredModel> = serde_json::from_value(raw)
                .map_err(|_| {
                    diagnostic(
                        ErrorCode::UpstreamUnavailable,
                        "invalid AWS model catalog",
                        "catalog_invalid",
                        "Refresh the provider catalog after checking AWS discovery permissions.",
                        Some("models_list"),
                    )
                })?;
            ensure!(models.len() <= 4096, "AWS model catalog exceeds its bounds");
            Ok(models)
        })
    }

    fn infer<'a>(&'a self, request: &'a InferenceRequest) -> BoxFuture<'a, InferenceResponse> {
        Box::pin(async move {
            self.infer_inner(request).await.map_err(|error| {
                if error.downcast_ref::<ProviderFailure>().is_some() {
                    error
                } else {
                    diagnostic(ErrorCode::InvalidRequest, "invalid AWS inference request", "invalid_request", "Check the selected AWS service, model configuration, and supported chat parameters.", Some("infer"))
                }
            })
        })
    }
}
fn diagnostic(
    code: ErrorCode,
    message: &str,
    reason: &str,
    action: &str,
    operation: Option<&str>,
) -> anyhow::Error {
    ProviderFailure {
        error: ProviderError {
            code,
            retryable: false,
            message: message.into(),
        },
        diagnostics: ProviderDiagnostics {
            reason: reason.into(),
            upstream_status: None,
            retry_after_ms: None,
            action: Some(action.into()),
            context: operation
                .map(|value| std::collections::BTreeMap::from([("operation".into(), value.into())]))
                .unwrap_or_default(),
        },
    }
    .into()
}
fn unsupported(message: &str) -> anyhow::Error {
    diagnostic(
        ErrorCode::UnsupportedOperation,
        message,
        "unsupported_operation",
        "Use an operation supported by the selected AWS backend and provider build.",
        None,
    )
}
fn upstream(message: &str) -> anyhow::Error {
    diagnostic(
        ErrorCode::UpstreamUnavailable,
        message,
        "invalid_response",
        "Check the endpoint response schema and supported inference configuration.",
        Some("infer"),
    )
}

impl AwsProvider {
    pub fn deployment_ref(&self, id: &str) -> Result<InferenceDeploymentRef> {
        if id.starts_with("bedrock/") {
            let parts: Vec<_> = id.split('/').collect();
            ensure!(
                parts.len() == 5
                    && parts[1].len() == 12
                    && parts[1].bytes().all(|c| c.is_ascii_digit())
                    && parts[2] == "us-east-2"
                    && parts[3] == "profiles"
                    && parts[4].starts_with("us.openai.")
                    && parts[4]
                        .bytes()
                        .all(|c| c.is_ascii_alphanumeric() || b".:-".contains(&c)),
                "invalid Bedrock selection reference"
            );
            return Ok(InferenceDeploymentRef {
                provider_id: id.into(),
            });
        }
        let parts: Vec<_> = id.splitn(4, '/').collect();
        ensure!(
            parts.len() == 4
                && parts[0] == "sagemaker"
                && parts[2] == "models"
                && !parts[1].is_empty()
                && parts[1].len() <= 63
                && parts[1]
                    .bytes()
                    .all(|b| b.is_ascii_alphanumeric() || b == b'-')
                && !parts[3].is_empty()
                && parts[3].len() <= 256
                && !parts[3].chars().any(char::is_whitespace),
            "use sagemaker/<endpoint-name>/models/<served-model>"
        );
        Ok(InferenceDeploymentRef {
            provider_id: id.into(),
        })
    }
    pub async fn wait_for(
        &self,
        resource: &InferenceDeploymentRef,
        wanted: magicmtn_sdk::InferenceDeploymentState,
        timeout: Duration,
    ) -> Result<InferenceDeployment> {
        ensure!(
            timeout.as_secs() > 0 && timeout.as_secs() <= 3600,
            "invalid wait timeout"
        );
        tokio::time::timeout(timeout, async {
            loop {
                let deployment = InferenceDeploymentBackend::status(self, resource).await?;
                if deployment.state == wanted {
                    return Ok(deployment);
                }
                ensure!(
                    deployment.state != magicmtn_sdk::InferenceDeploymentState::Failed,
                    "SageMaker deployment failed; inspect AWS resource state"
                );
                tokio::time::sleep(Duration::from_secs(2)).await;
            }
        })
        .await
        .context("SageMaker state wait timed out; no lifecycle mutation was repeated")?
    }
}
