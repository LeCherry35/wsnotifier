#!/usr/bin/env bash
# One-off prod cleanup for WWA Japan Round 4 (event c05f68cb), after the
# 2026-10-19 --force re-run romanized kanji names differently from 2026-10-12.
#
#   scripts/cleanup_japan_r4.sh                 # check, then clean up
#   scripts/cleanup_japan_r4.sh --dry-run       # check, print the commands only
#   scripts/cleanup_japan_r4.sh --merge-hirose  # also fold Hajime Hirose #716 into Kazu Hirose #155
#
# Run from the repo root on the prod host, after the `printed-names` deploy.
# Uses only `wsnotifier merge` and `wsnotifier alias`. Stops before any write
# if a rider id no longer has the name below.
set -euo pipefail

DRY_RUN=0
MERGE_HIROSE=0
for arg in "$@"; do
  case "$arg" in
    --dry-run) DRY_RUN=1 ;;
    --merge-hirose) MERGE_HIROSE=1 ;;
    *) echo "unknown option: $arg" >&2; exit 2 ;;
  esac
done

EXEC=(docker compose --profile cron exec -T app)

# id|expected name|kanji as printed on japan-wakesurfing.com/news/results20261004/
RIDERS='
713|Shunsuke Habara|羽原俊介
546|Shunsuke Hanehara|
547|Keisuke Hoshimoto|星本圭佑
154|Takayasu Aihara|粟飯原隆泰
714|Ren Ito|伊藤廉
715|Leon Takaiwa|高岩レオン
716|Hajime Hirose|広瀬一
155|Kazu Hirose|
717|Susumu Suesaki|末崎享
549|Toru Suezaki|
718|Masaharu Shimosako|下迫正治
550|Shoji Shimosako|
551|Yoshinao Mekata|目片良直
719|Nobuhide Kakizaki|柿﨑伸秀
720|Akihiro Murotani|室谷明宏
552|Yusuke Yamane|山根祐輔
553|Kota Shirai|白井耕太
554|Yuka Kagawa|香川由佳
555|Moeko Sasaki|佐々木萌子
721|Misao Yamazaki|山崎操
556|Yuka Maruyama|丸山優香
557|Sonoko Matsumoto|松本その子
722|Sei Aramaki|荒巻聖
558|Hijiri Aramaki|
723|Chihiro Mikami|三上ちひろ
559|Hiroaki Narita|成田洋明
560|Hirokazu Hashimoto|橋本浩和
561|Hiroshi Uemura|植村弘
'

echo "== 1. checking every rider id still has the expected name"
printf '%s' "$RIDERS" | "${EXEC[@]}" python -c '
import sys
from wsnotifier.config import load_config
from wsnotifier.db import make_engine, make_session_factory
from wsnotifier.models import Sportsman
bad = 0
with make_session_factory(make_engine(load_config()))() as session:
    for line in sys.stdin.read().splitlines():
        if not line.strip():
            continue
        rid, name, _ = line.split("|")
        row = session.get(Sportsman, int(rid))
        if row is None or row.name != name:
            print(f"  MISMATCH #{rid}: expected {name!r}, found {row.name if row else None!r}")
            bad += 1
print("  all ids match" if not bad else f"  {bad} mismatch(es)")
sys.exit(1 if bad else 0)
'

run() {
  echo "  + wsnotifier $*"
  if [ "$DRY_RUN" -eq 0 ]; then
    "${EXEC[@]}" wsnotifier "$@"
  fi
}

echo "== 2. folding each 2026-10-12 spelling into the rider who holds the medal"
run merge sportsmen 713 546
run merge sportsmen 717 549
run merge sportsmen 718 550
run merge sportsmen 722 558

HIROSE=716
if [ "$MERGE_HIROSE" -eq 1 ]; then
  echo "== 3. JUDGEMENT CALL: Hajime Hirose #716 is Kazu Hirose #155 (広瀬一 reads Kazu or Hajime)"
  run merge sportsmen 155 716
  HIROSE=155
else
  echo "== 3. skipped: Hirose #716 / #155 left apart (pass --merge-hirose to fold them)"
fi

echo "== 4. adding each rider's printed kanji as an alias"
printf '%s' "$RIDERS" | while IFS='|' read -r rid _ kanji; do
  [ -n "$kanji" ] || continue
  [ "$rid" = 716 ] && rid=$HIROSE
  run alias sportsman "$rid" "$kanji"
done

echo "== done. Verify through wsdb: 17 medals on c05f68cb, #546 #549 #550 #558 gone, kanji in aliases."
