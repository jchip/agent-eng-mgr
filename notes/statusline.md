# Shared status line

One script can save status data from Claude and agy for AEM. It then runs your own status line command, so the line you see stays the same. Install it once per assistant for all projects.

The script starts at `workspace.project_dir` in the JSON and looks up the nearest `.temp/eng-mgr/team.json` within that repository. Changing the working directory leaves the destination unchanged. Each project keeps the latest raw JSON for each session in its own private files.

| Assistant | File in the team directory |
| --- | --- |
| Claude Code | `status/claude-<session_id>.json` |
| agy | `status/agy-<conversation_id>.json` |

If the session has no ID, the project has no team, or a directory is linked or unsafe, the original command still receives the input. Teams stored outside the standard project directory need their own routing.

## Setup and removal

The lead can install the wrapper for either assistant.

```sh
python3 examples/statusline_setup.py install claude
python3 examples/statusline_setup.py install agy
```

To restore the original command, the lead uses the corresponding restore command.

```sh
python3 examples/statusline_setup.py restore agy
python3 examples/statusline_setup.py restore claude
```

- `install` changes `statusLine` in `~/.claude/settings.json` or `~/.gemini/antigravity-cli/settings.json`. Nothing changes until you run it.
- Your command becomes one quoted argument of the shared script. `restore` puts back the exact command and keeps your later edits to other settings.
- If you have no custom line, `restore` removes the added settings. For agy, `install` also sets `stack_with_default` so the built-in line stays visible.
- A second `install` changes nothing. After you move the AEM checkout, run it again to update the path.
- The helper refuses a disabled line, an unknown setting or an installed command that you edited. The file then stays as it was.
- The file is written as JSON with two-space indentation, so custom spacing is lost.
- A project can set its own Claude `statusLine`. That one replaces the user setting, and the shared script does not run there.
