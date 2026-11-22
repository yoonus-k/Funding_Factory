# `operator/` — who this installation belongs to

Four files, two of them tracked templates and two of them yours:

| file | tracked? | what |
|---|---|---|
| `operator.example.yaml` | **yes** | the template. Every field, and why it is there |
| `operator.yaml` | no — gitignored | **your** identity: control host, domain, firm, prop account |
| `operators.example.yaml` | **yes** | the template for watching several fleets |
| `operators.yaml` | no — gitignored | the fleets you aggregate, by pulled-snapshot path |

**This is NOT `src/tradesync/config/`.** That one is the *simulator's* parameters
— `defaults.yaml`, `regimes.yaml`, the trader archetypes, the firm rules the
model is measured against — and it ships inside the package. This folder is
*the installation's* identity and never ships anywhere. The two were nearly
given the same name, which would have made `fleetctl bootstrap --firms
src/tradesync/config/firms` read as a typo.

**Nothing secret is in here, by design.** Broker passwords live in the user
environment on a PC and in root-owned `chmod 600` `startup.ini` files on the
VPS; the dashboard and master keys are minted by `deploy.sh` into
`tradesync.env`. What is here is identity and topology — safe to name in a
message, and unsafe only in that inheriting someone *else's* copy points your
install at their money. That is exactly what happened before this folder
existed: `agents/prop.yaml` and `agents/hedge.yaml` were **tracked**, with real
broker logins in them, and `agents/run-prop.bat` passes that file straight to
the agent with no Save step.

`checks/operator.py` asserts all of it: the templates are tracked, the real
files are not, and no operator literal survives in a file that reads one.

## Getting started

```bash
cp operator/operator.example.yaml operator/operator.yaml
$EDITOR operator/operator.yaml
```

…or let the wizard write it, which validates every field as you type it:

```bash
python onboard.py
```

See [docs/guide/install.md](../docs/guide/install.md).
