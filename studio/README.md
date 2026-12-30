# Ararat Studio

A small visual editor for [Ararat](https://github.com/KathiraveluLab/Ararat) workflows. It draws a workflow's many-to-many hyperedges and lets you change which services they connect.

This is a prototype for the code challenge of Alaska GSoC 2027 Idea #14.

![Ararat Studio showing the multisource fusion workflow: six services joined by two diamond-shaped hyperedge junctions, with hyperedge 1 open in the inspector](docs/images/ararat-studio.png)

## Demo

[Watch the Ararat Studio demo on YouTube](https://youtu.be/vY6UBahbxh4)

## Overview

An Ararat hyperedge connects a set of source services to a set of destination services, and activates once all of its sources complete. In YAML, that relationship is spread across lists of numeric IDs. Drawing it as plain arrows between services hides which sources act together.

Ararat Studio gives each hyperedge its own junction, so the group stays visible and can be edited directly. The prototype covers only what the challenge asks for, using Ararat's `workflows/multisource_fusion.yaml` as its reference. It runs in the browser, needs no backend, and never executes a workflow.

## Features

- **Ararat YAML 1.2 import and export.** Open a workflow file, edit it and download the result.
- **Explicit hyperedge junctions.** Each many-to-many hyperedge is a diamond with one link per source and one per destination.
- **ANY join-mode badges.** A badge marks each service that can start after any one of its incoming hyperedges activates.
- **Interactive membership editing.** Add members by dragging. Add, replace or remove them in the inspector, which also works from the keyboard.
- **Undo and validation.** Duplicate members, a service on both sides of a hyperedge, cycles, direct service links and removal of the last member are refused with a reason.
- **Verified exports.** An unchanged workflow returns its original bytes. For an edited one, the supported fields, values and types that were parsed are compared with the expected result, and the export is refused if they do not match.

## Quick Start

You need Node 22.12 or later with npm. The prototype was tested with Node 24.24.0 and npm 11.21.3 on Linux (WSL 2). In WSL, use a Node installed inside Linux rather than the Windows one.

From the repository root:

```sh
npm ci
npm run dev
```

Open the address that Vite prints. The reference workflow loads with six services, two hyperedges and eight connections.

1. **Select** a diamond to see its hyperedge in the inspector.
2. **Add a source** by dragging from the round port of a service to the left port of a diamond. Try service 2 and hyperedge 1.
3. **Add a destination** by dragging from the right port of a diamond to the bar on the left of a service.
4. **Replace or remove** a member in the inspector.
5. **Export YAML** to download the workflow, and **Import YAML** to open it again.

## Architecture

The YAML document is the source of truth, and the canvas is a drawing of it.

```text
file bytes -> YAML document -> typed hypergraph -> canvas and inspector
                    ^                                      |
                    +------ validated membership edit <----+
```

- **Document first.** The canvas is never converted back into YAML. Fields it does not show, such as `json_input`, are carried by the document instead. Moving a card changes only the drawing.
- **`DocumentSession`** (`src/document/adapter.ts`) owns the original bytes, the current YAML document and the undo history. Every change goes through it.
- **Typed hypergraph projection.** The document is read into services and hyperedges with ordered source and destination lists (`src/domain`). IDs use BigInt, so large integers are not rounded. The canvas projection (`src/canvas/projection.ts`) then adds one junction per hyperedge. Junctions are never exported.
- **Validated editing.** Dragging and the inspector send the same edit command. The session applies it to a copy of the document, checks the complete typed result against the expected change, and only then accepts it. A failed edit leaves the workflow untouched.
- **Verified export.** An edited document is serialized and parsed again. Its fields, values and types must match the original plus the accepted edits, or nothing is exported. This check covers parsed content, not formatting.

## Testing

Results from a clean installation, using the versions listed in Quick Start:

| Check | Result |
| --- | --- |
| Clean installation (`npm ci`) | Passed |
| Type check and production build | Passed |
| Unit tests | 91/91 |
| Browser tests (Chromium) | 17/17 |
| Exports accepted by Ararat's parser | 65/65 (33 session files, 32 browser downloads) |
| Invalid parser controls rejected | 3/3 |

```sh
npm ci
npm test                                          # unit tests
npm run build                                     # type check and production build
npx playwright install --only-shell chromium      # once
npm run test:browser                              # built application in Chromium
```

If Chromium reports missing system libraries, `npx playwright install-deps chromium` installs them and needs administrator rights.

On the 8 GB test machine, a browser test has occasionally timed out while the page was loading. If that happens, run the browser tests again before the parser checks.

### Ararat parser checks

These need a checkout of Ararat next to this repository, at commit `818ce26f73e6c39e2f47ad7ff29b499b800b48ca`, with its Pixi environment installed. To use another location, change `ARARAT_REPO`. Run the browser tests first, because the last command checks the files they download.

```sh
export ARARAT_REPO="$(realpath ../Ararat)"
export ARARAT_ENV="$ARARAT_REPO/.pixi/envs/default"
export PATH="$ARARAT_ENV/bin:$PATH"
export MODULAR_HOME="$ARARAT_ENV/share/max"
export MOJO_PYTHON_LIBRARY="$ARARAT_ENV/lib/libpython3.14.so"
npm run test:parser                               # 33 session files
npm run test:parser -- test-results/downloads     # 32 browser downloads
```

PyYAML first compares every field and type with an expected result built separately from the TypeScript code. Ararat's own Mojo parser then reads each file. Both runs also check that the parser rejects the same three invalid files. No workflow or database is started.

## Future Northbound API Integration

**This is a proposal. Nothing in this section is implemented.** It is based on `scripts/northbound_api.py` at Ararat commit `818ce26`.

**`GET /topology`** could add live status to the canvas. Its services and hyperedges would be matched to the document by ID, and `status` and `last_output` would be shown as an overlay that is never written to the YAML. The response has no platform, image or JSON input, so it cannot replace the workflow file.

**`POST /hotswap`** could apply edited connections to a running workflow. It replaces all hyperedges at once, so the client must send every hyperedge, not only the changed one. After a successful response, the client should read `/topology` again to confirm the result. After an error, it should keep the draft and show the reason.

Two points need a design decision. The API has no revision check, so a later update can overwrite an earlier one. It also sends no CORS headers, so a browser client cannot call it from another origin. A small same-origin backend could forward requests and keep the access token out of the browser.

## Limitations

- **Editing scope.** You can edit which services belong to a hyperedge's sources and destinations. You cannot create or delete services or hyperedges. Editing metadata, such as names, labels, join modes and JSON settings, is outside the scope of this prototype.
- **Read-only files.** Workflows with cycles, explicit feedback settings, the legacy `source` field, unknown fields, multiline text or comments on source and destination lists open as read-only.
- **Rejected files.** Tags, anchors, aliases and values that YAML 1.2 and PyYAML may read differently, such as an unquoted `yes` or `1e-7`, are rejected.
- **Very small and very large decimals.** If a file contains a nonzero decimal closer to zero than `0.000001`, such as `0.0000001`, or a decimal of 10<sup>21</sup> or more, export is blocked after any edit. The unchanged file can still be downloaded.
- **Formatting of edited files.** The export check does not cover formatting, which can change. An edited file loses a byte order mark, CRLF line endings and extra spacing inside lists. Decimals with more digits than a 64-bit float can hold are shortened to the same stored value.
- **Layout.** Services are placed in simple columns. A link that runs backwards can pass behind a card until you move it, and positions are not saved.
- **Test coverage.** Browser tests cover desktop Chromium only. Other browsers and touch input are untested. The parser checks cover the test files, not every possible workflow.

## AI Assistance

**Classification: AI-Developed.** AI tools drafted most of the code, tests and documentation in this repository.

- **OpenAI Codex** drafted the initial project configuration, the YAML document and hypergraph code, the first unit tests and the parser checks.
- **Claude Code** drafted the canvas, inspector, styling, canvas unit tests and browser tests, made later changes to the document code, tests and parser checks, updated dependencies, and drafted this README.

Both tools also ran checks during development. The applicant set the scope, approved the design, carried out acceptance testing and is responsible for the submission.

## License

The original code of this prototype is licensed under the [Apache License 2.0](LICENSE).

[Ararat](https://github.com/KathiraveluLab/Ararat) is a KathiraveluLab project, also under the Apache License 2.0. Material taken from it keeps that license and attribution:

- `public/workflows/multisource_fusion.yaml` and `tests/fixtures/reference.yaml` are unmodified copies of Ararat's [`multisource_fusion.yaml`](https://github.com/KathiraveluLab/Ararat/blob/818ce26/workflows/multisource_fusion.yaml).
- The other files in `tests/fixtures` were written or modified for this prototype. Some are changed versions of that workflow.
