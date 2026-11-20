"""Rename firm_id 'wwa' -> 'reference' in a tradesync database.

Idempotent and safe to run twice. Every table carrying firm_id moves in one
transaction with foreign keys DEFERRED, because the parent row changes id
before its children do and between those statements the children point at an
id that does not exist yet.
"""
import sqlite3, sys

OLD, NEW = "wwa", "reference"
TABLES = ("firm", "prop_account", "cash_flow")

db = sys.argv[1]
c = sqlite3.connect(db)
c.row_factory = sqlite3.Row

before = {t: c.execute(f"SELECT COUNT(*) FROM {t} WHERE firm_id=?", (OLD,)).fetchone()[0]
          for t in TABLES}
if not any(before.values()):
    print(f"  {db}: nothing to migrate (already '{NEW}'?)")
    print("  firms:", [r[0] for r in c.execute("SELECT firm_id FROM firm")])
    sys.exit(0)

clash = c.execute("SELECT 1 FROM firm WHERE firm_id=?", (NEW,)).fetchone()
if clash:
    print(f"  REFUSED: a firm '{NEW}' already exists -- resolve by hand")
    sys.exit(1)

print("  before:", before)
c.execute("PRAGMA defer_foreign_keys=ON")
with c:
    for t in TABLES:
        c.execute(f"UPDATE {t} SET firm_id=? WHERE firm_id=?", (NEW, OLD))
after = {t: c.execute(f"SELECT COUNT(*) FROM {t} WHERE firm_id=?", (NEW,)).fetchone()[0]
         for t in TABLES}
print("  after :", after)
left = c.execute("SELECT COUNT(*) FROM firm WHERE firm_id=?", (OLD,)).fetchone()[0]
bad = c.execute("PRAGMA foreign_key_check").fetchall()
print(f"  rows still named '{OLD}': {left} | foreign key violations: {len(bad)}")
print("  firms:", [r[0] for r in c.execute("SELECT firm_id FROM firm")])
c.close()
