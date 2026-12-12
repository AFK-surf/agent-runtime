#!/usr/bin/env bash
trap 'if [[ $BENCH_DIR == /dev/shm/agent-bench.???????? ]]; then rm -rf -- "$BENCH_DIR"; test ! -e "$BENCH_DIR" || exit 1; echo "cleanup=verified"; fi' EXIT
BENCH_DIR=
set -euo pipefail
export LC_ALL=C
bin=${1:?usage: scripts/bench.sh RELEASE_BINARY [all|sessions|archive|discovery|pages|sample]}
suite=${2:-all}
[[ -x "$bin" && -x /usr/bin/time ]] || { echo "Release binary and GNU time required" >&2; exit 2; }
[[ $(stat -f -c %T /dev/shm) == tmpfs ]] || { echo "tmpfs required" >&2; exit 2; }
if [[ $suite == all || $suite == discovery ]]; then
  if (( $(df -B1 --output=avail /dev/shm | tail -1) < 2147483648 ||
        $(df --output=iavail /dev/shm | tail -1) < 600000 )); then
    echo "Discovery requires 2 GiB and 600000 free inodes on tmpfs" >&2
    exit 2
  fi
fi
BENCH_DIR=$(mktemp -d /dev/shm/agent-bench.XXXXXXXX)
export BENCH_DIR
findmnt -T "$BENCH_DIR" -o TARGET,FSTYPE,OPTIONS
df -h /dev/shm
df -i /dev/shm
uname -smr
lscpu | grep -E '^(CPU\(s\)|Model name|Thread\(s\) per core|Core\(s\) per socket):'
grep -E '^Mem(Total|Available):' /proc/meminfo
cat /proc/loadavg
sha256sum "$bin"
measure() {
  echo "phase=$1"
  local result="$BENCH_DIR/$1.result" timing="$BENCH_DIR/$1.time" rc=0
  /usr/bin/time -v -o "$timing" "$bin" "$1" > "$result" || rc=$?
  cat "$result" "$timing"
  if (( rc )); then return "$rc"; fi
  if [[ $1 == prepare-* ]]; then return; fi
  awk -v phase="$1" '
    function check(value, cap, unit) {
      printf " %s_margin_pct=%.3f", unit, (1-value/cap)*100
      if (value>cap) failed=1
    }
    NR==1 {
      for (i=1; i<=NF; i++) {
        split($i,part,"=")
        metric[part[1]]=part[2]+0
      }
    }
    /Maximum resident set size/ { rss=$NF/1024 }
    END {
      seconds=metric["elapsed_us"]/1000000
      if (rss<=0 || (phase!="archive" && seconds<=0)) exit 2
      printf "summary=%s rss_mib=%.3f", phase, rss
      if (phase=="sessions") {
        printf " sessions_s=%.2f events_s=%.2f", metric["sessions"]/seconds, metric["events"]/seconds
      } else if (phase=="archive") {
        if (metric["compress_us"]<=0 || metric["decompress_hash_us"]<=0) exit 2
        mib=metric["bytes"]/1048576*1000000
        printf " compress_mib_s=%.2f decompress_hash_mib_s=%.2f", mib/metric["compress_us"], mib/metric["decompress_hash_us"]
        check(rss,128,"rss")
      } else if (phase=="recover" || phase=="sweep") {
        check(seconds,phase=="recover" ? 0.1 : 10,"time")
        check(rss,512,"rss")
      } else {
        qps=metric["queries"]/seconds
        printf " qps=%.3f", qps
        if (phase=="pages") {
          printf " qps_margin_pct=%.3f", (qps/20-1)*100
          if (qps<20) failed=1
          check(rss,256,"rss")
        }
      }
      print failed ? " FAIL" : " PASS"
      exit failed
    }
  ' "$result" "$timing"
}
case "$suite" in
  all|sessions|archive|discovery|pages|sample) ;;
  *) echo "unknown suite" >&2; exit 2 ;;
esac
if [[ $suite == all || $suite == sessions ]]; then measure sessions; fi
if [[ $suite == all || $suite == archive ]]; then
  measure prepare-archive
  measure archive
  zstd -t "$BENCH_DIR/sealed.jsonl.zst"
  echo "zstd -t PASS"
fi
if [[ $suite == all || $suite == discovery ]]; then
  measure prepare-discovery
  measure recover
  measure sweep
fi
if [[ $suite == all || $suite == pages || $suite == sample ]]; then
  measure prepare-pages
  if [[ $suite == sample ]]; then measure sample; else measure pages; fi
fi
