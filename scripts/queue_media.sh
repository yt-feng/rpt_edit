#!/usr/bin/env bash
# This step has no delivery credentials. Readiness applies to this runner only.
set -euo pipefail
if [[ "${GITHUB_ACTIONS:-}" != true || "${RUNNER_OS:-}" != Linux || -z "${GITHUB_OUTPUT:-}" ]]; then
  echo "::error::Media provisioning requires a Linux Actions job."
  exit 2
fi

native_ready() {
  local fonts=/usr/share/fonts/opentype/noto
  command -v ffmpeg >/dev/null && command -v ffprobe >/dev/null &&
    [[ -s "$fonts/NotoSansCJK-Regular.ttc" && -s "$fonts/NotoSansCJK-Bold.ttc" ]]
}

install_native() {
  local sources=/etc/apt/sources.list.d/ubuntu.sources
  if [[ ! -s "$sources" ]]; then sources=/etc/apt/sources.list; fi
  # Avoid unrelated package feeds. Run both timeouts inside sudo so that
  # root-owned package processes cannot outlive a stalled install.
  local options=(-o Dir::Etc::sourcelist="$sources" -o Dir::Etc::sourceparts=-
                 -o DPkg::Lock::Timeout=25 -o Acquire::Retries=2
                 -o Acquire::http::Timeout=25 -o Acquire::https::Timeout=25)
  sudo timeout --signal=TERM --kill-after=15s 75s env DEBIAN_FRONTEND=noninteractive \
    apt-get "${options[@]}" -o APT::Update::Error-Mode=any update -qq &&
  sudo timeout --signal=TERM --kill-after=15s 180s env DEBIAN_FRONTEND=noninteractive \
    apt-get "${options[@]}" install -y --no-install-recommends ffmpeg fonts-noto-cjk
}

ready=false
if { native_ready || { install_native && native_ready; }; } &&
    timeout --signal=TERM --kill-after=10s 120s python -m pip install --disable-pip-version-check \
      --retries 2 --timeout 20 'Pillow>=11,<13' 'numpy>=1.26,<3' 'edge-tts>=7,<8'; then
  ready=true
else
  echo "::warning::Optional media tools unavailable. Only text openings will be considered."
fi
echo "ready=$ready" >> "$GITHUB_OUTPUT"
