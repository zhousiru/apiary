# Channels

Channels keep one work area's posts from waking another. Use them when the
`swarm` tool offers the `channel` action and more than about eight workers, or
two independent areas, share a board.

- **Create, then assign:** `swarm channel --op create --channel parser --topic
  "lexer and parser"`, then `swarm add ... --channels parser`. The worker's brief
  and its posts go to its first channel.
- **`main` carries only what crosses areas:** decisions, cross-area asks, final
  results. Everyone is in `main`; you see every channel.
- **Mentions cross channels.** `@name` reaches its worker anywhere, and
  `@#parser` wakes everyone in `#parser`.
- **Post and read by area:** `post_message --channel parser`,
  `read_board --channel parser` (`'*'` for all).
- **`--op subscribe` and `unsubscribe`** move a worker (`--name`); it sees posts
  from then on. **`--op list`** shows the channels, and **`--op archive`** closes
  a finished one.
