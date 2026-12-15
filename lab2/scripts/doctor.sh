#!/bin/sh
# make doctor: check the machine before `make up`. Installs nothing, changes nothing.
# Exit 1 if a required component is missing; warnings do not fail.
set -u
DOCKER="${DOCKER:-docker}"
GATEWAY_PORT="${GATEWAY_PORT:-8080}"
fail=0
ok()   { printf 'OK    %s\n' "$*"; }
warn() { printf 'WARN  %s\n' "$*"; }
bad()  { printf 'FAIL  %s\n' "$*"; fail=1; }

# Base images that must exist for the host architecture (pinned in compose and Dockerfiles).
IMAGES="postgres:17.12-bookworm rabbitmq:4.1-management-alpine nginx:1.28-alpine python:3.12-slim-bookworm"

host_arch="$(uname -m)"
case "$host_arch" in
  arm64|aarch64) want=arm64; ok "host architecture $host_arch" ;;
  x86_64|amd64)  want=amd64; ok "host architecture $host_arch (CI-like)" ;;
  *)             want="$host_arch"; warn "host architecture $host_arch is not tested" ;;
esac

if [ "$(uname -s)" = Darwin ]; then
  mem_gib=$(( $(sysctl -n hw.memsize) / 1073741824 ))
  ok "Mac: $(sysctl -n machdep.cpu.brand_string 2>/dev/null), $(sysctl -n hw.ncpu) CPU, ${mem_gib} GiB RAM, macOS $(sw_vers -productVersion)"
fi
free_gib=$(df -Pk . | awk 'NR==2 {print int($4/1048576)}')
[ "$free_gib" -ge 10 ] && ok "host disk free ${free_gib} GiB" || warn "host disk free ${free_gib} GiB (< 10)"

for tool in make python3 openssl; do
  command -v "$tool" >/dev/null 2>&1 && ok "$tool found" || bad "$tool missing"
done

if ! command -v "$DOCKER" >/dev/null 2>&1; then
  bad "docker CLI not found. Install Docker Desktop (Apple Silicon) or add /Applications/Docker.app/Contents/Resources/bin to PATH. Verify: docker --version"
  exit 1
fi
ok "$("$DOCKER" --version)"
if "$DOCKER" compose version >/dev/null 2>&1; then
  ok "$("$DOCKER" compose version)"
else
  bad "docker compose plugin missing (comes with Docker Desktop). Verify: docker compose version"
fi

info="$("$DOCKER" info --format '{{.Architecture}} {{.NCPU}} {{.MemTotal}} {{.ServerVersion}}' 2>/dev/null)"
if [ -z "$info" ]; then
  bad "Docker engine not reachable. Start Docker Desktop (open -a Docker), wait for the whale icon, verify: docker info"
  exit 1
fi
set -- $info
eng_arch=$1; eng_cpu=$2; eng_mem_mib=$(( $3 / 1048576 )); ok "engine $4, arch $eng_arch"
case "$eng_arch" in aarch64|arm64) eng=arm64 ;; x86_64) eng=amd64 ;; *) eng=$eng_arch ;; esac
[ "$eng" = "$want" ] || warn "engine arch $eng differs from host $want (emulation?)"
[ "$eng_cpu" -ge 2 ] && ok "engine CPUs $eng_cpu" || bad "engine CPUs $eng_cpu (< 2)"
if [ "$eng_mem_mib" -ge 6144 ]; then ok "engine memory ${eng_mem_mib} MiB"
elif [ "$eng_mem_mib" -ge 3072 ]; then warn "engine memory ${eng_mem_mib} MiB: B1 fits, OSRM later needs more (>= 6 GiB)"
else bad "engine memory ${eng_mem_mib} MiB (< 3 GiB): raise it in Docker Desktop → Settings → Resources"; fi
eng_disk=$("$DOCKER" run --rm alpine:3.22 df -Pk /  2>/dev/null | awk 'NR==2 {print int($4/1048576)}')
[ -n "$eng_disk" ] && { [ "$eng_disk" -ge 10 ] && ok "engine disk free ${eng_disk} GiB" || warn "engine disk free ${eng_disk} GiB (< 10)"; } \
  || warn "engine disk not measured (alpine:3.22 not available offline)"

for img in $IMAGES; do
  archs=$("$DOCKER" manifest inspect "$img" 2>/dev/null | python3 -c 'import json,sys
d=json.load(sys.stdin); print(" ".join(sorted({m["platform"]["architecture"] for m in d.get("manifests",[])})))' 2>/dev/null)
  if [ -z "$archs" ]; then
    if "$DOCKER" image inspect "$img" >/dev/null 2>&1; then
      ok "image $img present locally ($("$DOCKER" image inspect -f '{{.Architecture}}' "$img")), registry not checked"
    else
      warn "image $img: registry not reachable, cannot verify linux/$want"
    fi
  else
    case " $archs " in *" $want "*) ok "image $img has linux/$want" ;;
      *) bad "image $img has no linux/$want ($archs)" ;; esac
  fi
done

if (exec 3<>/dev/tcp/127.0.0.1/"$GATEWAY_PORT") 2>/dev/null || nc -z 127.0.0.1 "$GATEWAY_PORT" 2>/dev/null; then
  if "$DOCKER" ps --format '{{.Names}} {{.Ports}}' | grep -q "127.0.0.1:$GATEWAY_PORT->"; then
    ok "port $GATEWAY_PORT is used by our running gateway"
  else
    bad "port $GATEWAY_PORT is busy: free it or set GATEWAY_PORT in lab2/.env"
  fi
else
  ok "port $GATEWAY_PORT free"
fi

[ -f lab2/.env ] && ok "lab2/.env exists (values not shown)" || warn "lab2/.env missing: make up creates it (make env)"

[ $fail -eq 0 ] && echo "doctor: OK" || echo "doctor: FAILED"
exit $fail
