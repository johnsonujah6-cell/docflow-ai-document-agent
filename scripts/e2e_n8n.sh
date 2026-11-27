#!/usr/bin/env bash
# End-to-end test through the REAL n8n upload form (made-up sample documents only).
# Usage: bash scripts/e2e_n8n.sh   (n8n on :5678 and `docflow serve` on :8000 must be running)
set -u
cd "$(dirname "$0")/.."
OUT=data/e2e_runs/$(date +%Y%m%d-%H%M%S)
mkdir -p "$OUT"
FORM=http://localhost:5678/form/docflow-upload
EMAIL=e2e-test@docflow.test

submit() {  # $1 = case name, $2 = file, $3 = mime type
  echo "== $1: $2 (started $(date +%H:%M:%S))"
  local start=$(date +%s)
  curl -s -m 60 -o "$OUT/$1.submit.json" -w "http=%{http_code}" \
    -F "field-0=@samples/$2;type=$3" -F "field-1=Let DocFlow decide" -F "field-2=$EMAIL" "$FORM"
  # n8n answers at once with {"formWaitingUrl": ...} and keeps working; that URL shows the
  # form's ending page once the workflow has finished (up to ~10 min on the free Gemini tier).
  local wait_url
  wait_url=$(grep -o '"formWaitingUrl":"[^"]*"' "$OUT/$1.submit.json" | cut -d'"' -f4)
  if [ -z "$wait_url" ]; then echo " (no waiting URL; see $OUT/$1.submit.json)"; return; fi
  for _ in $(seq 1 120); do
    # n8n holds this request open until the workflow finishes, so allow the full 10 minutes.
    curl -s -m 660 -o "$OUT/$1.html" "$wait_url" || continue
    # Stop once the ending page shows an outcome (the workflow's ending pages all use these words).
    # Check the visible text only (the raw HTML's scripts can contain words like "error").
    tr '\n' ' ' < "$OUT/$1.html" | sed -e 's/<style.*<\/style>//;s/<script.*<\/script>//;s/<[^>]*>/ /g' \
      | grep -q -i -E 'refused|approved|review|duplicate|rejected|error|could not|failed' && break
    sleep 5
  done
  echo " seconds=$(( $(date +%s) - start ))"
  # The form's ending page tells the user the outcome; print its visible text.
  tr '\n' ' ' < "$OUT/$1.html" | sed -e 's/<style.*<\/style>//;s/<script.*<\/script>//;s/<[^>]*>/ /g' | tr -s ' \t' ' ' | head -c 400; echo
}

submit 1_normal_receipt  rcp_001_supermarket.jpg image/jpeg
submit 2_injection       inv_007_injection.pdf   application/pdf
submit 3_duplicate       inv_008_usd_resent.pdf  application/pdf
echo "== done; pages saved in $OUT"
