# NewDA — Excalidraw Experiments and CLI Trace Tools

A development workspace combining an experimental Excalidraw checkout with command-line tools for capturing AI coding-agent traces.

## What is included

| Directory | Contents |
| --- | --- |
| `excalidraw/` | Excalidraw source with local changes to asynchronous element ID allocation and related flows/tests |
| `cli-trace-extractor/` | Python proxy and transcript-capture tooling for supported coding CLIs |

The Excalidraw changes include a configurable asynchronous ID allocator, updates to element factories and callers, an associated codemod, and test changes. They are preserved development work, not a claim that the fork passes its full test suite.

## Excalidraw development

Install the Node.js and Yarn versions specified by the included Excalidraw manifests, then run:

```bash
cd excalidraw
yarn install
yarn start
```

See [Excalidraw's README](excalidraw/README.md) and its development documentation for the complete setup and test commands.

## Trace extractor

Use Python and [uv](https://docs.astral.sh/uv/):

```bash
cd cli-trace-extractor
uv sync
uv run python main.py --help
```

The extractor uses a local MITM proxy to capture supported CLI requests. Optional terminal transcript capture also requires `tmux`. Certificate initialization, CLI-specific launch options, and output formats are described in the [extractor README](cli-trace-extractor/README.md).

## Data boundaries

Captured conversations, agent-home databases, logs, credentials, installed dependencies, and runtime caches are excluded from this public source archive. Trace capture can contain prompts, source code, and service responses; review captures before sharing them.

## Attribution

The drawing application is derived from [excalidraw/excalidraw](https://github.com/excalidraw/excalidraw); its original license and notices are retained under `excalidraw/`. The local development snapshot is based on upstream commit `28a9b1711dc0625b8ab5d643dc871810ee13642f`. Bundled extractor documentation and notices remain with its source.
