#!/usr/bin/env bash
# Compile PropHedgeSimulator and deploy it to the MT5 terminal.
#
# DEPLOY TARGET: MQL5\Experts\Prop_Hedge\  -- this is the folder the Strategy
# Tester actually loads (Navigator: Experts\Prop_Hedge\PropHedgeSimulator).
# A stray second copy at Experts\PropHedgeSimulator.ex5 once caused a run to
# silently execute a stale binary, so this script keeps exactly ONE copy and
# deletes that root duplicate if it reappears.
#
#   ./build.sh          compile + deploy
#   ./build.sh test     also build the validation script into MQL5\Scripts
set -u

SRC="D:\\Users\\yoonus\\Documents\\GitHub\\Trading\\Prop_Hedge"
SRC_UNIX="D:/Users/yoonus/Documents/GitHub/Trading/Prop_Hedge"
TERMINAL="C:/Users/yoonus/AppData/Roaming/MetaQuotes/Terminal/D0E8209F77C8CF37AD8BF550E51FF075"
DEST="$TERMINAL/MQL5/Experts/Prop_Hedge"
METAEDITOR="C:/Program Files/MetaTrader 5/MetaEditor64.exe"

compile() { # $1 = path relative to project root
  local rel="$1" name result
  name=$(basename "$rel")
  "$METAEDITOR" /compile:"$SRC\\${rel//\//\\}" /log:"$SRC\\build.log" >/dev/null 2>&1
  # NOTE: MetaEditor's exit code is the FILE COUNT, not an error count.
  # The log's "Result:" line is the only truth.
  result=$(tr -d '\0' < "$SRC_UNIX/build.log" | grep -a "^Result:" | tail -1)
  echo "  $name -> ${result:-NO Result LINE - compile did not run}"
  tr -d '\0' < "$SRC_UNIX/build.log" | grep -aE ": (error|warning) " | head -20
  case "$result" in *"0 errors"*) return 0;; *) return 1;; esac
}

echo "Compiling..."
compile "PropHedgeSimulator.mq5" || { echo "BUILD FAILED - nothing deployed"; exit 1; }
[ "${1:-}" = "test" ] && { compile "Tools/Validate_PortfolioMath.mq5" || exit 1; }

echo "Deploying to Experts\\Prop_Hedge\\ ..."
mkdir -p "$DEST/Include/Vendor" "$DEST/Tools"
cp "$SRC_UNIX/PropHedgeSimulator.ex5" "$DEST/"
cp "$SRC_UNIX/PropHedgeSimulator.mq5" "$DEST/"
cp "$SRC_UNIX"/Include/*.mqh          "$DEST/Include/"
cp "$SRC_UNIX"/Include/Vendor/*.mqh   "$DEST/Include/Vendor/"
cp "$SRC_UNIX"/Tools/*.mq5            "$DEST/Tools/" 2>/dev/null
echo "  PropHedgeSimulator.ex5 + .mq5 + Include/ + Tools/  -> Experts\\Prop_Hedge\\"

# kill the duplicate that shadows this one in the Navigator
if [ -f "$TERMINAL/MQL5/Experts/PropHedgeSimulator.ex5" ]; then
  rm -f "$TERMINAL/MQL5/Experts/PropHedgeSimulator.ex5"
  echo "  removed stale duplicate Experts\\PropHedgeSimulator.ex5"
fi

if [ "${1:-}" = "test" ]; then
  cp "$SRC_UNIX/Tools/Validate_PortfolioMath.ex5" "$TERMINAL/MQL5/Scripts/" 2>/dev/null \
    && echo "  Validate_PortfolioMath.ex5 -> MQL5\\Scripts\\"
fi

rm -f "$SRC_UNIX/build.log"
echo
echo "Deployed binary:"; ls -la "$DEST/PropHedgeSimulator.ex5"
echo "Run: Experts\\Prop_Hedge\\PropHedgeSimulator  (right-click Navigator -> Refresh first)"
