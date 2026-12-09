## Roblox profile

Rojo maps the filesystem into the place (see `default.project.json`):

| path          | becomes                                          |
|---------------|--------------------------------------------------|
| `src/shared/` | ReplicatedStorage.Shared (ModuleScripts)         |
| `src/server/` | ServerScriptService.Server                       |
| `src/client/` | StarterPlayer.StarterPlayerScripts.Client        |
| `tests/*.spec.luau` | Lune tests (`lune run`), outside Studio    |

Rules:
- Put game logic in pure ModuleScripts under `src/shared/` with no Roblox services, so Lune can test it.
  Server and client scripts stay thin: they wire services to those modules.
- Each feature's verification includes a Lune spec. Example: `lune run tests/Inventory.spec.luau && make check`.
- The server is authoritative. Never trust values sent from the client through RemoteEvents; validate them on the server.
- Toolchain versions are pinned in `rokit.toml`. Change them there, nowhere else.
- `make dev` runs `rojo serve`. Connect from the Studio Rojo plugin to play-test by hand.
- Limit: things that only work in Studio (physics, UI, DataStores) are not covered by `make check`. Note them in progress.md for a human play-test.
