#!/usr/bin/env bash
set -euo pipefail

# Network-conditioned agentic benchmark runner
# Runs the Python benchmark under normal and degraded network conditions.
#
# Uses macOS dummynet (dnctl) + pfctl to shape traffic to api.openai.com.
# Requires sudo for dnctl/pfctl.
#
# Profiles:
#   baseline  — no shaping
#   degraded  — 150ms delay + 2% packet loss + 1 Mbit/s bandwidth
#
# Usage:
#   source .venv/bin/activate
#   export OPENAI_API_KEY=sk-...
#   ./agentic-benchmark/benchmark.sh [--model gpt-4o-mini] [--runs 3]

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
PROJECT_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"
TIMESTAMP="$(date +%Y%m%d-%H%M%S)"
RESULTS_DIR="$SCRIPT_DIR/results-${TIMESTAMP}"
mkdir -p "$RESULTS_DIR"

MODEL="${MODEL:-gpt-4o-mini}"
RUNS="${RUNS:-3}"
CELLS="${CELLS:-1,2,3}"

# Parse args
while [[ $# -gt 0 ]]; do
  case "$1" in
    --model) MODEL="$2"; shift 2 ;;
    --runs)  RUNS="$2"; shift 2 ;;
    --cells) CELLS="$2"; shift 2 ;;
    *) echo "Unknown arg: $1"; exit 1 ;;
  esac
done

PROFILES="baseline degraded"
PF_RULES_FILE="$(mktemp /tmp/agentic-bench-pf.XXXXXX)"
PF_ANCHOR="agentic_bench"

# Resolve api.openai.com IP addresses
resolve_openai_ips() {
  # Get all IPs for api.openai.com
  dig +short api.openai.com 2>/dev/null | grep -E '^[0-9]+\.' || \
    host api.openai.com 2>/dev/null | grep "has address" | awk '{print $NF}'
}

# --- Cleanup function ---
cleanup() {
  echo ""
  echo "Cleaning up network shaping..."
  sudo pfctl -a "$PF_ANCHOR" -F all 2>/dev/null || true
  sudo dnctl pipe 10 delete 2>/dev/null || true
  sudo dnctl pipe 11 delete 2>/dev/null || true
  rm -f "$PF_RULES_FILE"
  echo "Cleanup done."
}
trap cleanup EXIT

# --- Apply network shaping ---
apply_shaping() {
  local params="$1"

  # Create pipes for outbound and inbound
  sudo dnctl pipe 10 config $params  # outbound to OpenAI
  sudo dnctl pipe 11 config $params  # inbound from OpenAI

  # Get OpenAI IPs
  local ips
  ips=$(resolve_openai_ips)

  # Build pf rules
  > "$PF_RULES_FILE"
  for ip in $ips; do
    echo "dummynet out proto tcp from any to $ip port 443 pipe 10" >> "$PF_RULES_FILE"
    echo "dummynet in proto tcp from $ip port 443 to any pipe 11" >> "$PF_RULES_FILE"
  done

  sudo pfctl -a "$PF_ANCHOR" -f "$PF_RULES_FILE" 2>/dev/null
  sudo pfctl -e 2>/dev/null || true

  echo "  Applied shaping ($params) for IPs: $(echo $ips | tr '\n' ' ')"
}

remove_shaping() {
  sudo pfctl -a "$PF_ANCHOR" -F all 2>/dev/null || true
  sudo dnctl pipe 10 delete 2>/dev/null || true
  sudo dnctl pipe 11 delete 2>/dev/null || true
}

# --- Profile parameters ---
profile_params() {
  case "$1" in
    baseline) echo "" ;;
    degraded) echo "delay 1000 plr 0.05 bw 1Mbit/s" ;;
    *) echo ""; echo "Unknown profile: $1" >&2; exit 1 ;;
  esac
}

# --- Main ---

echo "=== Agentic Coding Benchmark (Network-Conditioned) ==="
echo "  Model: $MODEL"
echo "  Runs: $RUNS"
echo "  Cells: $CELLS"
echo "  Results: $RESULTS_DIR"
echo ""

# Check for API key
if [ -z "${OPENAI_API_KEY:-}" ]; then
  if [ -f "$PROJECT_DIR/.env" ]; then
    source "$PROJECT_DIR/.env"
    export OPENAI_API_KEY
    echo "  Loaded API key from .env"
  else
    echo "ERROR: OPENAI_API_KEY not set and no .env file found"
    exit 1
  fi
fi

# Check venv
if [ -z "${VIRTUAL_ENV:-}" ]; then
  if [ -d "$PROJECT_DIR/.venv" ]; then
    source "$PROJECT_DIR/.venv/bin/activate"
    echo "  Activated venv from $PROJECT_DIR/.venv"
  else
    echo "ERROR: No virtual environment active. Run: source .venv/bin/activate"
    exit 1
  fi
fi

# Prompt for sudo once upfront
sudo -v
while true; do sudo -n true; sleep 50; kill -0 "$$" || exit; done 2>/dev/null &

for profile in $PROFILES; do
  params="$(profile_params "$profile")"

  echo ""
  echo "===== Profile: $profile ====="
  if [ -n "$params" ]; then
    echo "  Network params: $params"
  fi

  if [ "$profile" = "baseline" ]; then
    remove_shaping
  else
    apply_shaping "$params"
  fi

  # Small delay to let shaping take effect
  sleep 1

  OUTPUT_FILE="$RESULTS_DIR/results-${profile}.json"

  echo "  Running benchmark..."
  python3 "$SCRIPT_DIR/benchmark.py" \
    --model "$MODEL" \
    --runs "$RUNS" \
    --cells "$CELLS" \
    --output "$OUTPUT_FILE" \
    2>&1 | tee "$RESULTS_DIR/log-${profile}.txt"

  # Remove shaping between profiles
  if [ "$profile" != "baseline" ]; then
    remove_shaping
  fi

  echo ""
  echo "  Results saved to: $OUTPUT_FILE"
done

echo ""
echo "=== All profiles complete ==="
echo "Results directory: $RESULTS_DIR"

# Generate combined report
python3 -c "
import json, glob, os, sys

results_dir = '$RESULTS_DIR'
files = sorted(glob.glob(os.path.join(results_dir, 'results-*.json')))

print()
print('=' * 120)
print('COMBINED RESULTS ACROSS NETWORK PROFILES')
print('=' * 120)

for f in files:
    profile = os.path.basename(f).replace('results-', '').replace('.json', '')
    with open(f) as fh:
        data = json.load(fh)

    print(f'\n--- Profile: {profile} ---')
    print(f\"{'Approach':<20} {'Total Turns':>12} {'Total Tools':>12} {'Avg TTFT':>10} {'Total Time':>12} {'Total Bytes':>12}\")
    print('-' * 88)

    for approach, results in data['results'].items():
        valid = [r for r in results if not r.get('error')]
        if not valid:
            print(f'{approach:<20} {\"ALL ERRORS\":>12}')
            continue
        total_turns = sum(r['total_turns'] for r in valid)
        total_tools = sum(r['total_tool_calls'] for r in valid)
        avg_ttft = sum(r['avg_ttft_ms'] for r in valid) / len(valid)
        total_time = sum(r['total_time_ms'] for r in valid)
        total_bytes = sum(r['total_bytes_sent'] + r['total_bytes_received'] for r in valid)
        print(f'{approach:<20} {total_turns:>12} {total_tools:>12} {avg_ttft:>9.0f}ms {total_time:>11.0f}ms {total_bytes:>12,}')
" 2>&1 | tee "$RESULTS_DIR/combined-report.txt"
