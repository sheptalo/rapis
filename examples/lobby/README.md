# Lobby API

A small Rapis app that creates a game room and looks it up. It demonstrates
a typed JSON body, path and query parameters, typed JSON responses, and errors.

Run from the root of this checkout using [uv](https://docs.astral.sh/uv/):

```bash
uv run granian examples.lobby.main:app
```

Rooms live in memory and disappear when the server restarts. Keep the default
single worker: workers do not share room state.

## Try it

Create a room (HTTP `201`; `capacity` defaults to 4). Save the returned
`id`; the first room after startup has ID `1`.

```bash
curl -i http://127.0.0.1:8000/rooms \
  -H 'Content-Type: application/json' \
  -d '{"name":"Night Shift","host":"pilot"}'
```

Read that room (HTTP `200`). Omit `include_members` to leave the member list
out of the response.

```bash
curl -i 'http://127.0.0.1:8000/rooms/1?include_members=true'
```

Try an invalid capacity (HTTP `400`; valid values are 2 through 16), then
an unknown room (HTTP `404`):

```bash
curl -i http://127.0.0.1:8000/rooms \
  -H 'Content-Type: application/json' \
  -d '{"name":"Night Shift","host":"pilot","capacity":1}'
curl -i http://127.0.0.1:8000/rooms/9999
```
