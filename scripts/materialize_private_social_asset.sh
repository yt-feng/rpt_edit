#!/usr/bin/env bash
set -euo pipefail

workspace="$(pwd -P)"
prompt_root="${1:-prompts}"
if [[ "$prompt_root" != /* ]]; then
  prompt_root="$workspace/$prompt_root"
fi
prompt_root="$(cd "$prompt_root" && pwd -P)"
case "$prompt_root/" in
  "$workspace/"*) ;;
  *)
    echo "social asset target must stay inside the repository" >&2
    exit 2
    ;;
esac

# Keep the subscriber PDF card independent of WeChat posts and site imagery.
ciphertext="$workspace/prompts/private_assets/social-card.jpg.enc"
key_name=PORTAL_PRIVATE_PUBLISH_ASSET_KEY
case "${2:-}" in
  "") ;;
  --market-views)
    ciphertext="$workspace/prompts/private_assets/mv-reader-card.jpg.enc"
    key_name=MARKET_VIEWS_CARD_KEY_V1
    ;;
  --wechat)
    mid_target="$prompt_root/zsxq_mid.jpg"
    rm -f -- "$mid_target"
    : "${WECHAT_MID_CARD_KEY:?WECHAT_MID_CARD_KEY is required for WeChat drafts}"
    ;;
  *) echo "unknown publishing image option" >&2; exit 2 ;;
esac
if [[ -z "${!key_name:-}" ]]; then
  echo "$key_name is required" >&2
  exit 2
fi
target="$prompt_root/zsxq_img.jpg"
if [[ ! -f "$ciphertext" ]]; then
  echo "encrypted social asset bundle is missing" >&2
  exit 2
fi

temporary="$(mktemp "${RUNNER_TEMP:-${TMPDIR:-/tmp}}/portal-private-social.XXXXXX")"
trap 'rm -f "$temporary"' EXIT
umask 077

openssl enc -d -aes-256-cbc -pbkdf2 -md sha256 \
  -in "$ciphertext" \
  -out "$temporary" \
  -pass "env:$key_name"

magic="$(LC_ALL=C od -An -tx1 -N3 "$temporary" | tr -d ' \n')"
if [[ "$magic" != "ffd8ff" ]]; then
  echo "decrypted social asset failed validation" >&2
  exit 2
fi

if [[ "${2:-}" == "--market-views" ]]; then
  digest="$(openssl dgst -sha256 -r "$temporary" | awk '{print $1}')"
  if [[ "$digest" != "242211938d82cd9d2863ca868d3340279d1e74881c07f5e2b54d8bfa23431844" ]]; then
    echo "Market Views subscriber card failed validation" >&2
    exit 2
  fi
  echo "Verified Market Views subscriber card v1"
fi
install -m 0600 "$temporary" "$target"
echo "private social asset materialized"

if [[ "${2:-}" == "--wechat" ]]; then
  openssl enc -d -aes-256-cbc -pbkdf2 -md sha256 \
    -in "$workspace/prompts/private_assets/mid-card.jpg.enc" \
    -out "$temporary" \
    -pass env:WECHAT_MID_CARD_KEY
  digest="$(openssl dgst -sha256 -r "$temporary" | awk '{print $1}')"
  if [[ "$digest" != "66c4ff0ed10e6e305c9230660b91ba0e9b75bbf7f1f7f9c9676051515160a00b" ]]; then
    echo "decrypted WeChat mid-article image failed validation" >&2
    exit 2
  fi
  install -m 0600 "$temporary" "$mid_target"
  echo "private WeChat mid-article image materialized"
fi
