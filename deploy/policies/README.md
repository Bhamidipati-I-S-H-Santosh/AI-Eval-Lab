# Admission policies and manual verification

Release images (`v*` tags) are pushed to
`ghcr.io/bhamidipati-i-s-h-santosh/ai-eval-lab` by
[`.github/workflows/supply-chain.yml`](../../.github/workflows/supply-chain.yml),
signed keylessly with cosign (GitHub OIDC, no long-lived keys), given a signed
CycloneDX SBOM attestation and SLSA build provenance. Background:
[docs/supply-chain.md](../../docs/supply-chain.md).

| File | For |
|---|---|
| `sigstore-cluster-image-policy.yaml` | [Sigstore policy-controller](https://docs.sigstore.dev/policy-controller/overview/) `ClusterImagePolicy` |
| `kyverno-verify-images.yaml` | [Kyverno](https://kyverno.io/docs/writing-policies/verify-images/sigstore/) `ClusterPolicy` with `verifyImages` |

Both admit a Zenspector image only if:

1. the signing certificate was issued for the workflow
   `Bhamidipati-I-S-H-Santosh/AI-Eval-Lab/.github/workflows/supply-chain.yml`
   running for a `refs/tags/v*` ref,
2. the issuer is `https://token.actions.githubusercontent.com`, and
3. a CycloneDX SBOM attestation from the same identity is attached.

A fork must change the image name and the identity. Neither policy has been
applied to a live cluster from this repository yet; dry-run them first
(`kubectl apply --dry-run=server`), and put the Kyverno rule in `Audit` mode
before `Enforce`.

## Verifying an image by hand

Requires [cosign](https://docs.sigstore.dev/cosign/system_config/installation/)
v2.4+ (the workflow signs with cosign v3) and, for provenance, the GitHub CLI.
Always verify a **digest**, not a tag: tags can move.

```bash
IMAGE=ghcr.io/bhamidipati-i-s-h-santosh/ai-eval-lab
TAG=v0.3.0
# Resolve the tag to a digest once, then use only the digest.
DIGEST=$(docker buildx imagetools inspect "$IMAGE:$TAG" --format '{{json .Manifest.Digest}}' | tr -d '"')
REF="$IMAGE@$DIGEST"

IDENTITY="https://github.com/Bhamidipati-I-S-H-Santosh/AI-Eval-Lab/.github/workflows/supply-chain.yml@refs/tags/$TAG"
ISSUER="https://token.actions.githubusercontent.com"

# 1. Signature: made by this workflow, for this tag, via GitHub OIDC
cosign verify --certificate-identity "$IDENTITY" --certificate-oidc-issuer "$ISSUER" "$REF"

# 2. SBOM attestation: verify it, then extract the CycloneDX document
cosign verify-attestation --type cyclonedx \
  --certificate-identity "$IDENTITY" --certificate-oidc-issuer "$ISSUER" "$REF" \
  | jq -r '.payload' | base64 -d | jq '.predicate' > zenspector-sbom.cdx.json

# 3. SLSA build provenance (GitHub artifact attestations)
gh attestation verify "oci://$REF" --repo Bhamidipati-I-S-H-Santosh/AI-Eval-Lab \
  --signer-workflow Bhamidipati-I-S-H-Santosh/AI-Eval-Lab/.github/workflows/supply-chain.yml
```

To accept any release tag rather than one, replace `--certificate-identity`
with `--certificate-identity-regexp '^https://github\.com/Bhamidipati-I-S-H-Santosh/AI-Eval-Lab/\.github/workflows/supply-chain\.yml@refs/tags/v.+$'`.

What a failure means:

| Output | Meaning |
|---|---|
| `no matching signatures` | not signed, or signed by a different identity / issuer: do not run it |
| `none of the expected identities matched` | signed, but by another workflow, repository or ref |
| `no matching attestations` | signature fine but the SBOM attestation is missing |

### Signature format note

cosign v3 (installed by `sigstore/cosign-installer` v4) writes signatures as
Sigstore bundles attached through the OCI referrers API. If your admission
controller only reads the older `sha256-<digest>.sig` tags, upgrade the
controller, or add `--new-bundle-format=false --use-signing-config=false` to the
`cosign sign` / `cosign attest` steps in the workflow. Confirm with your
controller's release notes; this combination has not been tested here.
