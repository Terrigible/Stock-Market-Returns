# Agent Instructions

## Python Environment

Before running any commands, ensure the virtual environment is activated:

**Windows:**

```powershell
.venv/Scripts/Activate.ps1
```

**macOS/Linux:**

```bash
source .venv/bin/activate
```

## Commits

Use conventional commits. For a single-file change, the scope is the file's full repo-relative path, including its extension: `fix(funcs/loaders_pl.py): strip literal "1_" prefix from inverted FX columns`. The user settled on this format on 2026-10-14.
