#!/usr/bin/env bash
# FlashCUA in one command. Safe to run again: only what is missing or changed is done.
#   ./run.sh          set up this machine and the GPU server, wait for the model, open the panel
#   ./run.sh server   the same without the panel
#   ./run.sh stop     stop the GPU server and free its GPUs
set -euo pipefail
cd "$(dirname "$(readlink -f "$0")")"
HOST="${HOST:-tk@yetiarch}"
RELAY="${RELAY:-192.168.232.115:9000}"
MODEL="${MODEL:-/mnt/asus_card/hfdownloader/Models/Jaython/Qwen4-35B-A3B-FP8-Uncensored/Jaython/Qwen4-35B-A3B-FP8-Uncensored}"
say() { printf '\033[1m==> %s\033[0m\n' "$*"; }
gpu() { ssh -o BatchMode=yes -o ConnectTimeout=5 -o ServerAliveInterval=20 "$HOST" "$@"; }

case "${1:-}" in
  ""|server) ;;
  stop) gpu 'docker rm -f flashcua-qwen4 >/dev/null 2>&1 || true; rm -f ~/flashcua-server/run/ready'; say "GPU server stopped"; exit ;;
  *) sed -n '3,5p' "$0" >&2; exit 2 ;;
esac

# ---- this machine
[ -x .venv/bin/python ] || uv venv --python 3.12 .venv
.venv/bin/python -c 'import PySide6, mss, Xlib, numpy, PIL, faster_whisper, nvidia.cublas, nvidia.cudnn' 2>/dev/null || {
  say "Installing Python packages"
  uv pip install -q --python .venv/bin/python pyside6 mss python-xlib numpy pillow faster-whisper nvidia-cublas-cu12 nvidia-cudnn-cu12
}
[ -f .target/release/liblivenet.so ] && [ -x .target/release/livenet ] || { say "Building the network library"; live/net/build.sh -q; }
mkdir -p -m 700 live/.run
[ -s live/.run/key ] || (umask 077; openssl rand -hex 12 > live/.run/key)
[ -s live/.run/endpoint ] || echo "$RELAY" > live/.run/endpoint

# ---- the GPU server's files
new=$(mktemp -d); trap 'rm -rf "$new"' EXIT
mkdir "$new/live"; cp live/{server,session,wire,ril}.py live/prompt.txt "$new/live/"; install -m 600 live/.run/key "$new/key"
cat > "$new/flashcua.yml" <<'EOF'
# On top of qwen4-35b.yml: the same image, GPUs and model, with FlashCUA's server instead of the chat API.
services:
  vllm-server:
    container_name: flashcua-qwen4
    network_mode: host
    ports: !reset []
    environment: {LIVENET: /livenet.so, LIVE_PORT: "9000", LIVE_KEY: "${LIVE_KEY:?}", PYTHONUNBUFFERED: "1"}
    volumes:
      - ${HOME}/flashcua-server/live:/live:ro
      - ${HOME}/flashcua-server/live/net/target-bookworm/release/liblivenet.so:/livenet.so:ro
      - ${HOME}/flashcua-server/run:/run/liverun
    entrypoint: [python3, /live/server.py, /run/liverun]
    command: [--model, /model, --trust-remote-code, --pipeline-parallel-size, "4", --distributed-executor-backend, mp,
      --max-model-len, "131072", --max-num-seqs, "1", --max-num-batched-tokens, "2048", --prefix-match-unit, "64",
      --encoder-cache-size, "16384", --gpu-memory-utilization, "0.97", --limit-mm-per-prompt, '{"image":256,"video":0}',
      --mm-processor-kwargs, '{"images_kwargs":{"size":{"shortest_edge":4096,"longest_edge":1048576}}}',
      --disable-flashinfer-autotune, --kv-cache-dtype, fp8, --attention-config.indexer_kv_dtype, bf16,
      --speculative-config, '{"method":"mtp","num_speculative_tokens":3,"index_share_for_mtp_iteration":true}']
EOF
cat > "$new/start.sh" <<EOF
#!/usr/bin/env bash
# Written by run.sh; the panel's "Start GPU Server" runs it too.
set -euo pipefail
cd ~/flashcua-server; rm -f run/ready; touch run/go
docker rm -f flashcua-qwen4 >/dev/null 2>&1 || true
for _ in {1..10}; do busy=\$(nvidia-smi -i 0,1,3,4 --query-compute-apps=pid,process_name,used_memory --format=csv,noheader); [ -n "\$busy" ] || break; sleep 1; done
[ -z "\$busy" ] || { printf 'GPUs 0,1,3,4 are in use by something else:\n%s\n' "\$busy" >&2; exit 1; }
export LIVE_KEY="\$(cat key)"
exec /usr/local/bin/tk-ai-model.sh qwen4-35b --model-path '$MODEL' -f ~/flashcua-server/flashcua.yml -p flashcua up -d
EOF
chmod +x "$new/start.sh"
want=$(cd "$new" && find . -type f -print0 | sort -z | xargs -0 sha256sum | sha256sum | cut -c1-16)

say "GPU server ($HOST)"
gpu 'mkdir -p ~/flashcua-server/{live,run}; cd ~/flashcua-server/run; [ -s options.json ] || echo "{\"sizes\":[[1280,736]]}" > options.json'
if ! gpu 'test -f ~/flashcua-server/live/net/target-bookworm/release/liblivenet.so'; then
  say "Building the server's network library"
  rsync -a --exclude 'target*' live/net "$HOST:flashcua-server/live/"
  gpu 'docker run --rm -u "$(id -u):$(id -g)" -v ~/flashcua-server/live/net:/src -w /src -e CARGO_HOME=/src/target-bookworm/cargo -e CARGO_TARGET_DIR=/src/target-bookworm rust:1-slim-bookworm cargo build --release --locked -q'
fi

# ---- the model: started only if it is not up with exactly these files
if [ "$(gpu 'cd ~/flashcua-server/run; [ "$(docker inspect -f "{{.State.Running}}" flashcua-qwen4 2>/dev/null)" = true ] && cat deployed 2>/dev/null' || true)" != "$want" ]; then
  say "Starting Qwen4 on GPUs 0,1,3,4"
  rsync -rpc "$new/" "$HOST:flashcua-server/"
  gpu "~/flashcua-server/start.sh && echo $want > ~/flashcua-server/run/deployed"
fi
gpu 'cd ~/flashcua-server/run
for _ in {1..300}; do
  [ -f ready ] && { [ $SECONDS -lt 3 ] || echo; exit 0; }
  [ "$(docker inspect -f "{{.State.Running}}" flashcua-qwen4 2>/dev/null)" = true ] || break
  printf "\r    loading the model, usually 3 to 6 minutes: %d s" $SECONDS
  sleep 3
done
echo; echo "The model did not come up:" >&2; docker logs --tail 30 flashcua-qwen4 >&2; exit 1'
say "Ready"

[ "${1:-}" = server ] || { rm -rf "$new"; exec .venv/bin/python live/panel.py; }
