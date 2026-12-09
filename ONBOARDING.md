# Fable-director — team onboarding (auto-updating install)

## On Windows: two things first

The hooks run in the Git Bash of Git for Windows and need a real Python. Before installing:

1. Install **Git for Windows** (https://git-scm.com/download/win), if Claude Code is not already using it.
2. Install **Python 3.8+** from https://www.python.org/downloads/ and, in the installer's first screen, tick
   **Add python.exe to PATH**. Not the Microsoft Store one.
3. Turn off the Store alias: Settings → Apps → Advanced app settings → **App execution aliases**, switch off
   `python.exe` and `python3.exe` (they only open the Store).
4. In a new terminal, `python --version` must say 3.8 or newer. Then follow the standard route below.

If you skip this, the first session says in one line what is missing and how to fix it; fable-director stays off
until then, and nothing else breaks.

## Standard route (one command, zero maintenance)

```bash
claude plugin install fable-director --marketplace frsorrentino/fable-director
```

One command on Claude Code 2.1.292 or newer: it adds the marketplace if it is
not there yet. On an older Claude Code, two commands:

```bash
claude plugin marketplace add frsorrentino/fable-director
claude plugin install fable-director@fsorrentino --scope user
```

Done. At the first session the plugin **enables its own auto-update** for this marketplace
and says so in one line. From then on Claude Code downloads new versions in the background
and every new session starts on the latest one — no user action, ever.

- Opting out: set `"autoUpdate": false` under `extraKnownMarketplaces.fsorrentino` in
  `~/.claude/settings.json`. The plugin never overrides an expressed choice (true or false).
- A `/reload-plugins` notification may appear after an update: optional — it only applies
  the new version to the *current* session instead of the next one.

## No-CLI route (paste a prompt instead)

Same result via a settings.json edit — useful when the CLI is unavailable or you prefer
Claude to do it. Paste into any Claude Code session:

```
Configure the fable-director plugin with automatic updates. Do exactly this:

1. Open ~/.claude/settings.json (create it with {} if missing). Back it up first.
2. MERGE-edit, preserving every existing key:
   - In "extraKnownMarketplaces": if a "fsorrentino" entry with a "directory"
     source already exists, replace it; otherwise add:
       "fsorrentino": {
         "source": { "source": "github", "repo": "frsorrentino/fable-director" },
         "autoUpdate": true
       }
   - In "enabledPlugins" add: "fable-director@fsorrentino": true
3. Re-validate the JSON (it must parse). If invalid, restore the backup and tell me.
4. Touch nothing else in the file. Do not use "claude plugin" commands.
5. Confirm what you wrote and tell me to restart Claude Code once.
```

Then restart Claude Code once.

## After install (one-off, recommended)

1. Initialize the playbook (lives outside the plugin, updates never touch it):
   `cp <cache>/fable-director/playbook-template.md ~/.claude/delega-playbook.md`
   — or ask Claude in-session; see [INSTALL.md](INSTALL.md) § 3.
2. Enable the statusline: `/fable-director:statusline` → restart.
3. Optional but worth it: connect free-tier external executors — [INSTALL.md](INSTALL.md) § 4b.

## Migrating from a zip / local-directory install

Zip and directory installs never self-update (no remote to pull from) — and the sentinel
leaves them alone by design (they are the development route). Migrate once:

```bash
claude plugin uninstall fable-director
claude plugin install fable-director --marketplace frsorrentino/fable-director
```

On Claude Code older than 2.1.292, replace the second line with the two commands
of the standard route.

Auto-update then self-enables at the first session, as above.
