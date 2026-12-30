# OPA sidecar with the remediation policy built in, so the running policy is versioned
# with the image. Build from the repository root:
#   docker build -f infra/docker/opa.Dockerfile -t triage-opa .
FROM openpolicyagent/opa:1.23.3-static
COPY packages/policies/remediation_policy.rego /policies/remediation_policy.rego
CMD ["run", "--server", "--addr=127.0.0.1:8181", "/policies/remediation_policy.rego"]
