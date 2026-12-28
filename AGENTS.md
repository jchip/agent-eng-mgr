# Rules for agents in this repo

- Generic only. No names, hosts, addresses, paths, accounts or texts of a real team or product, also not in tests and examples.
- Standard library only. As little code as possible.
- `eng` types into a window only from the fixed list in the code. Never free text: typed text looks like the user's own words.
- `eng` never approves, never judges a failure, never pushes, merges, releases or deletes, and stops nothing that it didn't start.
- Each rule has a test. Plant a fault and see the test go red.
- Tests use their own tmux server and a temporary folder, never a live team.
- Commit messages: one line, no body, no trailer. Never push without the owner's word.
