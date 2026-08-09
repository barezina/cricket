#!/usr/bin/env bash
#
# Deploys the whole thing. Safe to run repeatedly.
#
#   ./deploy.sh
#
# On the very first run you must supply the coaches' password:
#
#   ADMIN_PASSWORD='something-good' ./deploy.sh
#
# Later runs reuse the stored password and session key unless you set
# ADMIN_PASSWORD again to change it.

set -euo pipefail

DOMAIN="${DOMAIN:-cricket.freewifi.click}"
HOSTED_ZONE_ID="${HOSTED_ZONE_ID:-Z077435029S70L35MDWIF}"   # freewifi.click
REGION="${REGION:-ap-southeast-2}"
STACK="${STACK:-cricket}"
CERT_STACK="${STACK}-cert"

cd "$(dirname "$0")"

ACCOUNT=$(aws sts get-caller-identity --query Account --output text)
ARTIFACT_BUCKET="${STACK}-deploy-${ACCOUNT}"

step() { printf '\n\033[1;32m==>\033[0m %s\n' "$1"; }

stack_exists() {
  aws cloudformation describe-stacks --stack-name "$1" --region "$2" >/dev/null 2>&1
}

# ---------------------------------------------------------------------------
step "Certificate (us-east-1)"
aws cloudformation deploy \
  --stack-name "$CERT_STACK" \
  --template-file infra/cert.yaml \
  --region us-east-1 \
  --no-fail-on-empty-changeset \
  --parameter-overrides "DomainName=$DOMAIN" "HostedZoneId=$HOSTED_ZONE_ID"

CERT_ARN=$(aws cloudformation describe-stacks \
  --stack-name "$CERT_STACK" --region us-east-1 \
  --query "Stacks[0].Outputs[?OutputKey=='CertificateArn'].OutputValue" \
  --output text)
echo "    $CERT_ARN"

# ---------------------------------------------------------------------------
step "Packaging the API"
if ! aws s3api head-bucket --bucket "$ARTIFACT_BUCKET" >/dev/null 2>&1; then
  echo "    creating $ARTIFACT_BUCKET"
  aws s3 mb "s3://$ARTIFACT_BUCKET" --region "$REGION" >/dev/null
  aws s3api put-public-access-block --bucket "$ARTIFACT_BUCKET" \
    --public-access-block-configuration \
    "BlockPublicAcls=true,IgnorePublicAcls=true,BlockPublicPolicy=true,RestrictPublicBuckets=true"
fi

BUILD=$(mktemp -d)
trap 'rm -rf "$BUILD"' EXIT
# No third-party dependencies: boto3 ships with the Lambda runtime.
(cd api && zip -q -r "$BUILD/api.zip" lambda_function.py)
# Content-addressed key, so CloudFormation only rolls the function when the
# code actually changed.
HASH=$(shasum -a 256 "$BUILD/api.zip" | cut -c1-12)
ARTIFACT_KEY="api-${HASH}.zip"
aws s3 cp "$BUILD/api.zip" "s3://$ARTIFACT_BUCKET/$ARTIFACT_KEY" --only-show-errors
echo "    $ARTIFACT_KEY"

# ---------------------------------------------------------------------------
step "Main stack ($REGION)"
PARAMS=(
  "DomainName=$DOMAIN"
  "HostedZoneId=$HOSTED_ZONE_ID"
  "CertificateArn=$CERT_ARN"
  "ArtifactBucket=$ARTIFACT_BUCKET"
  "ArtifactKey=$ARTIFACT_KEY"
)

if stack_exists "$STACK" "$REGION"; then
  # Omitted NoEcho parameters keep their existing values.
  [ -n "${ADMIN_PASSWORD:-}" ] && PARAMS+=("AdminPassword=$ADMIN_PASSWORD")
else
  if [ -z "${ADMIN_PASSWORD:-}" ]; then
    echo "First deploy needs a password: ADMIN_PASSWORD='...' ./deploy.sh" >&2
    exit 1
  fi
  PARAMS+=("AdminPassword=$ADMIN_PASSWORD")
  PARAMS+=("SessionSecret=$(openssl rand -hex 32)")
fi

aws cloudformation deploy \
  --stack-name "$STACK" \
  --template-file infra/main.yaml \
  --region "$REGION" \
  --capabilities CAPABILITY_IAM \
  --no-fail-on-empty-changeset \
  --parameter-overrides "${PARAMS[@]}"

output() {
  aws cloudformation describe-stacks --stack-name "$STACK" --region "$REGION" \
    --query "Stacks[0].Outputs[?OutputKey=='$1'].OutputValue" --output text
}
SITE_BUCKET=$(output SiteBucketName)
DISTRIBUTION=$(output DistributionId)

# ---------------------------------------------------------------------------
step "Uploading the frontend"
aws s3 sync web/ "s3://$SITE_BUCKET/" \
  --delete \
  --cache-control "public, max-age=60" \
  --only-show-errors

aws cloudfront create-invalidation \
  --distribution-id "$DISTRIBUTION" --paths '/*' \
  --query 'Invalidation.Id' --output text >/dev/null

step "Done — https://$DOMAIN"
echo "    coaches: https://$DOMAIN/admin.html"
