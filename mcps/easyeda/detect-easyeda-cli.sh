#!/usr/bin/env bash
# Read-only cross-platform detector for built-in EasyEDA Pro / JLCEDA Pro CLI
# (works on macOS, Linux, Windows Git Bash / WSL; emits JSON).
set -euo pipefail

RUN_DOCTOR=0
if [ "${1:-}" = "--doctor" ]; then
  RUN_DOCTOR=1
fi

semver_ge() {
  local cur="$1" req="$2"
  [ -n "$cur" ] || return 1
  awk -v a="$cur" -v b="$req" 'BEGIN{
    split(a, A, "."); split(b, B, ".");
    for (i=1; i<=3; i++) {
      va = (i in A ? A[i]+0 : 0); vb = (i in B ? B[i]+0 : 0);
      if (va > vb) exit 0;
      if (va < vb) exit 1;
    }
    exit 0;
  }'
}

json_escape() {
  printf '%s' "$1" | sed 's/\\/\\\\/g; s/"/\\"/g' | tr '\r\n' '  '
}

declare -a CANDIDATES=()

add_if_exists() {
  local ed="$1" cmd="$2" path="$3" on_path="$4"
  if [ -x "$path" ] || [ -f "$path" ]; then
    CANDIDATES+=("${ed}|${cmd}|${path}|${on_path}")
  fi
}

for pair in "mainland:lceda-pro" "international:easyeda-pro"; do
  ed="${pair%%:*}"
  cmd="${pair##*:}"
  if p="$(command -v "$cmd" 2>/dev/null || true)" && [ -n "$p" ]; then
    add_if_exists "$ed" "$cmd" "$p" "true"
  fi
  for p in \
    "/c/Program Files/${cmd}/${cmd}.exe" \
    "/c/Program Files (x86)/${cmd}/${cmd}.exe" \
    "/mnt/c/Program Files/${cmd}/${cmd}.exe" \
    "/Applications/${cmd}.app/Contents/MacOS/${cmd}" \
    "/opt/${cmd}/${cmd}" \
    "/usr/bin/${cmd}" \
    "/usr/local/bin/${cmd}"; do
    add_if_exists "$ed" "$cmd" "$p" "false"
  done
done

ITEMS=""
COUNT=0
SEEN=""

for entry in "${CANDIDATES[@]}"; do
  IFS='|' read -r ed cmd exe on_path <<< "$entry"
  norm="$(cd "$(dirname "$exe")" 2>/dev/null && pwd)/$(basename "$exe")"
  case "$SEEN" in
    *"|${norm}|"*) continue ;;
  esac
  SEEN="${SEEN}|${norm}|"

  help_out="$("$exe" --help 2>/dev/null || true)"
  header="$(printf '%s\n' "$help_out" | awk 'NF{print; exit}')"
  ver="$(printf '%s' "$header" | sed -nE 's/.*([0-9]+\.[0-9]+\.[0-9]+).*/\1/p')"
  bid="$(printf '%s' "$header" | sed -nE 's/.*[0-9]+\.[0-9]+\.[0-9]+\.([0-9a-fA-F]+).*/\1/p')"

  g70=false; semver_ge "$ver" "4.1.70" && g70=true
  g79=false; semver_ge "$ver" "4.1.79" && g79=true
  g83=false; semver_ge "$ver" "4.1.83" && g83=true
  g91=false; semver_ge "$ver" "4.1.91" && g91=true
  g106=false; semver_ge "$ver" "4.1.106" && g106=true
  g118=false; semver_ge "$ver" "4.1.118" && g118=true
  upgrade=true; [ "$g118" = "true" ] && upgrade=false
  bmcp=false; printf '%s' "$help_out" | grep -q -- '--mcp' && bmcp=true

  doc_json=""
  if [ "$RUN_DOCTOR" -eq 1 ] && [ "$g70" = "true" ]; then
    doc_out="$("$exe" doctor 2>&1 || true)"
    doc_json=",\"doctor\":{\"output\":\"$(json_escape "$doc_out")\"}"
  fi

  item="{\"edition\":\"${ed}\",\"command\":\"${cmd}\",\"executable\":\"$(json_escape "$norm")\",\"on_path\":${on_path},\"version\":\"${ver}\",\"build_id\":\"${bid}\",\"header\":\"$(json_escape "$header")\",\"recommended_min\":\"4.1.118\",\"upgrade_advised\":${upgrade},\"gates\":{\"cli_supported\":${g70},\"wait_for_ready\":${g79},\"source_api\":${g83},\"pin_geometry\":${g91},\"persist_barrier\":${g106},\"consistent_barrier\":${g118},\"builtin_mcp\":${bmcp}}${doc_json}}"
  if [ -n "$ITEMS" ]; then ITEMS="${ITEMS},"; fi
  ITEMS="${ITEMS}${item}"
  COUNT=$((COUNT + 1))
done

OK=false
[ "$COUNT" -gt 0 ] && OK=true
printf '{"ok":%s,"count":%d,"installations":[%s]}\n' "$OK" "$COUNT" "$ITEMS"
