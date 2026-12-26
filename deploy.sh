#!/usr/bin/env bash
# Storyteller on AWS. Run in CloudShell:   bash deploy.sh
# Try Hindi too:   EXTRA_LANGUAGES=hi bash deploy.sh      Back to the standard list:   EXTRA_LANGUAGES= bash deploy.sh
# Run it again to update. Remove everything:   bash deploy.sh delete
set -euo pipefail
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
[ -f "$HERE/app/app.py" ] || { echo "Run this from the full repository: the app folder is missing."; exit 1; }
export AWS_PAGER=""
REGION="${STORY_REGION:-ap-southeast-2}"; export AWS_REGION="$REGION" AWS_DEFAULT_REGION="$REGION"
NAME=storyteller; ROLE=storyteller-lambda
ACCOUNT=$(aws sts get-caller-identity --query Account --output text)
BUCKET="storyteller-$ACCOUNT-$REGION"

if [ "${1:-}" = "delete" ]; then
  read -r -p "This permanently deletes the app and every saved story. Type DELETE to go on: " ok
  [ "$ok" = "DELETE" ] || { echo "Nothing was deleted."; exit 1; }
  aws lambda delete-function-url-config --function-name $NAME 2>/dev/null || true
  aws lambda delete-function --function-name $NAME 2>/dev/null || true
  aws iam delete-role-policy --role-name $ROLE --policy-name app 2>/dev/null || true
  aws iam delete-role --role-name $ROLE 2>/dev/null || true
  aws logs delete-log-group --log-group-name /aws/lambda/$NAME 2>/dev/null || true
  aws s3 rb "s3://$BUCKET" --force 2>/dev/null || true
  echo "Deleted."; exit 0
fi

WORK=$(mktemp -d); trap 'rm -rf "$WORK"' EXIT; cd "$WORK"
cp "$HERE/app/app.py" "$HERE/app/index.html" .
python3 - <<'PY_EOF'
import zipfile
with zipfile.ZipFile("app.zip", "w", zipfile.ZIP_DEFLATED) as z:
    for f in ("app.py", "index.html"):
        z.write(f)
PY_EOF

echo "1/5 Private storage"
if ! aws s3api head-bucket --bucket "$BUCKET" >/dev/null 2>&1; then
  if [ "$REGION" = "us-east-1" ]; then aws s3api create-bucket --bucket "$BUCKET" >/dev/null
  else aws s3api create-bucket --bucket "$BUCKET" --create-bucket-configuration LocationConstraint="$REGION" >/dev/null; fi
fi
aws s3api put-public-access-block --bucket "$BUCKET" --public-access-block-configuration \
  BlockPublicAcls=true,IgnorePublicAcls=true,BlockPublicPolicy=true,RestrictPublicBuckets=true

echo "2/5 Permissions"
cat > trust.json <<'J'
{"Version":"2012-10-17","Statement":[{"Effect":"Allow","Principal":{"Service":"lambda.amazonaws.com"},"Action":"sts:AssumeRole"}]}
J
cat > policy.json <<J
{"Version":"2012-10-17","Statement":[
{"Effect":"Allow","Action":["bedrock:InvokeModel"],"Resource":["arn:aws:bedrock:*::foundation-model/moonshotai.*","arn:aws:bedrock:::foundation-model/moonshotai.*","arn:aws:bedrock:*::foundation-model/amazon.nova*","arn:aws:bedrock:*:$ACCOUNT:inference-profile/*"]},
{"Effect":"Allow","Action":["polly:SynthesizeSpeech","polly:DescribeVoices"],"Resource":"*"},
{"Effect":"Allow","Action":["s3:GetObject","s3:PutObject"],"Resource":"arn:aws:s3:::$BUCKET/*"},
{"Effect":"Allow","Action":"s3:ListBucket","Resource":"arn:aws:s3:::$BUCKET"},
{"Effect":"Allow","Action":"lambda:InvokeFunction","Resource":"arn:aws:lambda:$REGION:$ACCOUNT:function:$NAME"},
{"Effect":"Allow","Action":["logs:CreateLogGroup","logs:CreateLogStream","logs:PutLogEvents"],"Resource":"arn:aws:logs:$REGION:$ACCOUNT:*"}]}
J
aws iam get-role --role-name $ROLE >/dev/null 2>&1 || aws iam create-role --role-name $ROLE --assume-role-policy-document file://trust.json >/dev/null
aws iam put-role-policy --role-name $ROLE --policy-name app --policy-document file://policy.json
ROLE_ARN=$(aws iam get-role --role-name $ROLE --query Role.Arn --output text)

echo "3/5 App"
EXTRA=$(printf %s "${EXTRA_LANGUAGES:-}" | tr -c "a-z" "+")
if aws lambda get-function --function-name $NAME >/dev/null 2>&1; then
  if [ -z "${EXTRA_LANGUAGES+set}" ]; then   # keep the earlier choice
    EXTRA=$(aws lambda get-function-configuration --function-name $NAME --query 'Environment.Variables.EXTRA_LANGUAGES' --output text); [ "$EXTRA" != "None" ] || EXTRA=""
  fi
  CODE=$(aws lambda get-function-configuration --function-name $NAME --query Environment.Variables.ACCESS_CODE --output text)
  VARS="Variables={BUCKET=$BUCKET,ACCESS_CODE=$CODE,DAILY_LIMIT=${DAILY_LIMIT:-10},EXTRA_LANGUAGES=${EXTRA:-none}}"
  aws lambda update-function-code --function-name $NAME --zip-file fileb://app.zip >/dev/null
  aws lambda wait function-updated-v2 --function-name $NAME
  aws lambda update-function-configuration --function-name $NAME --timeout 900 --memory-size 512 --environment "$VARS" >/dev/null
  aws lambda wait function-updated-v2 --function-name $NAME
else
  CODE=$(python3 -c 'import secrets; print("-".join("".join(secrets.choice("abcdefghjkmnpqrstuvwxyz23456789") for _ in range(4)) for _ in range(4)))')
  VARS="Variables={BUCKET=$BUCKET,ACCESS_CODE=$CODE,DAILY_LIMIT=${DAILY_LIMIT:-10},EXTRA_LANGUAGES=${EXTRA:-none}}"
  made=""
  for try in 1 2 3 4 5 6 7 8; do   # a new role takes a few seconds to become usable
    if aws lambda create-function --function-name $NAME --runtime python3.13 --handler app.handler --role "$ROLE_ARN" \
        --zip-file fileb://app.zip --timeout 900 --memory-size 512 --environment "$VARS" >/dev/null 2>err.txt; then made=1; break; fi
    grep -q "cannot be assumed" err.txt || { cat err.txt; exit 1; }
    sleep 5
  done
  [ -n "$made" ] || { cat err.txt; exit 1; }
  aws lambda wait function-active-v2 --function-name $NAME
fi
# Never repeat a failed step by itself: it would be paid for again.
aws lambda put-function-event-invoke-config --function-name $NAME --maximum-retry-attempts 0 >/dev/null

echo "4/5 Web address"
aws lambda get-function-url-config --function-name $NAME >/dev/null 2>&1 || \
  aws lambda create-function-url-config --function-name $NAME --auth-type NONE >/dev/null
allow() { aws lambda add-permission --function-name $NAME --principal '*' "$@" >/dev/null 2>perm.txt || grep -q ResourceConflictException perm.txt || { cat perm.txt; exit 1; }; }
allow --statement-id PublicUrl --action lambda:InvokeFunctionUrl --function-url-auth-type NONE
allow --statement-id PublicUrlInvoke --action lambda:InvokeFunction --invoked-via-function-url
URL=$(aws lambda get-function-url-config --function-name $NAME --query FunctionUrl --output text)

echo "5/5 Testing the page and the voice"
sleep "${STORY_WAIT:-8}"
STATUS=$(curl -s -o /dev/null -w '%{http_code}' "$URL" || true)
[ "$STATUS" = "200" ] && echo "    page: works" || echo "    page: answered $STATUS. Wait a minute and open the address below."
if aws polly synthesize-speech --engine generative --voice-id Kajal --language-code en-IN --output-format mp3 --text "Ready." t.mp3 >/dev/null 2>p.txt
then echo "    voice: works"; else echo "    voice: FAILED"; cat p.txt; fi

echo
echo "Open:         $URL"
echo "Access code:  $CODE"
echo "Keep the code private: anyone who has it can spend your credits."
