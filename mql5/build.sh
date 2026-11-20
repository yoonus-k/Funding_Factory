#!/usr/bin/env bash
# Compile PropHedgeSimulator and deploy it to the MT5 terminal.
#
# DEPLOY TARGET: MQL5\Experts\Prop_Hedge\  -- the folder the Strategy
# Tester actually loads (Navigator: Experts\Prop_Hedge\PropHedgeSimulator).
# A stray second copy at Experts\PropHedgeSimulator.ex5 once caused a run to
# silently execute a stale binary, so this script keeps exactly ONE copy and
# deletes that root duplicate if it reappears.
#
#   ./build.sh          compile + deploy
#   ./build.sh test     also build the validation script into MQL5\Scripts
set -u

# **THE ROOT IS THIS SCRIPT'S OWN DIRECTORY, NOT A TYPED PATH.** Both names
# below were literals ending in Prop_Hedge, so renaming the checkout to
# Funding_Factory broke every compile and every copy in here -- and MetaEditor
# reports a missing file exactly as it reports a clean build, because its exit
# code is a FILE COUNT and a log with no "Result:" line is all you get.
SRC_UNIX="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SRC="$(cygpath -w "$SRC_UNIX" 2>/dev/null || printf %s "$SRC_UNIX")"

# This script lives in mql5/, so SRC_UNIX above IS the mql5 root and the
# tester is one level in. `tester/` is ONE SELF-CONTAINED UNIT
# that has to stay that way: PropHedgeSimulator includes "Include/..."
# relative to itself and Scripts/ includes "../Include/...", so the EA,
# Include/ and Scripts/ are siblings here exactly as they are in the terminal
# folder below. That arrangement is the compiler's requirement, not a taste.
TESTER="tester"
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
compile "$TESTER/PropHedgeSimulator.mq5" || { echo "BUILD FAILED - nothing deployed"; exit 1; }
[ "${1:-}" = "test" ] && { compile "$TESTER/Scripts/Validate_PortfolioMath.mq5" || exit 1; }

echo "Deploying to Experts\\Prop_Hedge\\ ..."
mkdir -p "$DEST/Include/Vendor" "$DEST/Scripts"
cp "$SRC_UNIX/$TESTER/PropHedgeSimulator.ex5" "$DEST/"
cp "$SRC_UNIX/$TESTER/PropHedgeSimulator.mq5" "$DEST/"
cp "$SRC_UNIX/$TESTER"/Include/*.mqh        "$DEST/Include/"
cp "$SRC_UNIX/$TESTER"/Include/Vendor/*.mqh "$DEST/Include/Vendor/"
cp "$SRC_UNIX/$TESTER"/Scripts/*.mq5        "$DEST/Scripts/" 2>/dev/null
echo "  PropHedgeSimulator.ex5 + .mq5 + Include/ + Scripts/  -> Experts\\Prop_Hedge\\"

# kill the duplicate that shadows this one in the Navigator
if [ -f "$TERMINAL/MQL5/Experts/PropHedgeSimulator.ex5" ]; then
  rm -f "$TERMINAL/MQL5/Experts/PropHedgeSimulator.ex5"
  echo "  removed stale duplicate Experts\\PropHedgeSimulator.ex5"
fi

if [ "${1:-}" = "test" ]; then
  cp "$SRC_UNIX/$TESTER/Scripts/Validate_PortfolioMath.ex5" "$TERMINAL/MQL5/Scripts/" 2>/dev/null \
    && echo "  Validate_PortfolioMath.ex5 -> MQL5\\Scripts\\"
fi

rm -f "$SRC_UNIX/build.log"
echo
echo "Deployed binary:"; ls -la "$DEST/PropHedgeSimulator.ex5"
echo "Run: Experts\\Prop_Hedge\\PropHedgeSimulator  (right-click Navigator -> Refresh first)"
