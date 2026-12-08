#!/bin/bash
# Run from the repository root against a prepared-cache lab_web container with --network none.
set -euo pipefail
[[ $# == 7 ]] || { echo "usage: $0 CLIP ATLAS ATLAS_BLEND HTTP_CONTAINER HTTP_PORT PLAYWRIGHT_NODE_MODULES OUTPUT"; exit 2; }
clip=$(realpath "$1")
atlas=$(realpath "$2")
static_blend=$(realpath "$3")
server=$4
port=$5
sdk=$(realpath "$6")
out=$(realpath -m "$7")
[[ "$(docker inspect --format '{{.HostConfig.NetworkMode}}' "$server")" == none ]]
mkdir -p "$out"/{browser,motion,combined,static,matched-cuda,matched-optix,matched-cpu}
isolation=(--rm --pull never --read-only --cap-drop ALL --security-opt no-new-privileges:true
  --tmpfs /tmp:rw,exec,size=4g,mode=1777 --user "$(id -u):$(id -g)" -e HOME=/tmp)
set -x
docker image inspect --format '{{.Id}} {{json .RepoDigests}}' \
  hmm-portability-renderer:final mcr.microsoft.com/playwright:v1.64.1-noble
docker run "${isolation[@]}" --gpus all --network "container:$server" --shm-size=1g \
  -e NODE_PATH=/sdk -e NVIDIA_DRIVER_CAPABILITIES=compute,utility,graphics -e HMM_BROWSER_GPU=1 \
  -v "$sdk:/sdk:ro" -v "$PWD/tests/anatomy_lab_e2e:/checks:ro" -v "$clip:/clip:ro" \
  -v "$out/browser:/evidence:rw" --entrypoint sh mcr.microsoft.com/playwright:v1.64.1-noble -c '
    set -eu
    nvidia-smi --query-gpu=name,driver_version,memory.total --format=csv
    nvidia-smi --query-gpu=timestamp,memory.used,utilization.gpu --format=csv -lms 250 >/evidence/gpu-vram.csv &
    monitor=$!
    trap "kill $monitor 2>/dev/null || true" EXIT
    node /checks/full_anatomy_browser.cjs "http://127.0.0.1:$1" /clip /evidence
  ' sh "$port" >"$out/browser/render.log" 2>&1

blend() {
  local role=$1 backend=$2 scene=$3 name=$4
  shift 4
  local gpu=(--gpus all)
  [[ "$backend" == CPU ]] && gpu=()
  docker run "${isolation[@]}" "${gpu[@]}" --network none -v "$PWD:/work:ro" -v "$clip:/clip:ro" \
    -v "$atlas:/atlas:ro" -v "$scene:/scene.blend:ro" -v "$out/$name:/evidence:rw" \
    --entrypoint sh hmm-portability-renderer:final -c '
      set -eu
      if [ "$2" != CPU ]; then
        nvidia-smi --query-gpu=name,driver_version,memory.total --format=csv
        nvidia-smi --query-gpu=timestamp,memory.used,utilization.gpu --format=csv -lms 500 >/evidence/gpu-vram.csv &
        monitor=$!
        trap "kill $monitor 2>/dev/null || true" EXIT
      fi
      exec_blender=/opt/blender/blender
      "$exec_blender" -b --disable-autoexec -t 6 /scene.blend --python-exit-code 1 \
        --python /work/tests/anatomy_lab_e2e/full_anatomy_render.py -- /clip /atlas /evidence "$@"
    ' sh "$role" "$backend" "$@" >"$out/$name/render.log" 2>&1
}
blend motion CUDA "$clip/render/scene.blend" matched-cuda --probe
blend motion OPTIX "$clip/render/scene.blend" matched-optix --probe
blend motion CPU "$clip/render/scene.blend" matched-cpu --probe
blend motion CUDA "$clip/render/scene.blend" motion
blend static CUDA "$static_blend" static
blend combined CUDA "$clip/render/full-atlas.blend" combined
python tests/anatomy_lab_e2e/full_anatomy_contact_sheet.py "$out/browser" "$out/static" "$out/motion" "$out" \
  --combined "$out/combined"
