# The Swarm UI's Overview

The Swarm UI builds its Overview from the board and roster. Two small things
from you make it read well: a plan file, and screenshots your workers flag.

Don't add a narrator; this Overview replaces it. Add one only when the user
asks for it by name.

## Write the plan

Once the workers are added, write the plan with
`"$SWARM" swarm plan --json - <<'EOF' ... EOF` (it lands in the swarm dir as
`plan.json`):

```json
{"goal": {"title": "Add import and export to projects", "line": "Both directions work from the project page."},
 "tasks": {"import": "Import a project from a file", "export": "Export a project to a file"},
 "threads": [{"id": "t-files", "title": "Project files", "goal": "A project survives export and import.",
              "tasks": ["import", "export"]}]}
```

-   `goal.title` is 4 to 8 words and `goal.line` at most 12.
-   `tasks` names each worker's piece in a few words.
-   `threads` are 1 to 6 groups by the outcome they deliver, never by agent,
    and every worker sits in one.
-   Rewrite the file when you add workers, move work, or the goal changes;
    nothing else. Status, blockers and asks come from the board, so never put
    them here.

## Screenshots for the timeline

When the user asked for a change they can see (UI, layout, visuals), tell each
worker who takes screenshots, in its brief, to flag the ones that show a step
on its own line of the post:

```
Screenshot: <absolute path> | what changed, at most 10 words
```

-   Save them under `$SWARM_DIR/../../screenshots/<worker name>/` (workers
    have `$SWARM_DIR` set); the UI shows nothing from outside the swarm's
    brain folder.
-   Same screen, size and theme each time, full window, no crops or diffs.
-   Skip this for backend, infra, data or docs work.
