# Ararat workflow demo

This is a small visual editor for [Ararat](https://github.com/KathiraveluLab/Ararat) workflow files. I am submitting it for the GSoC 2027 code challenge, University of Alaska, idea 14.

It opens an Ararat YAML file, draws the workflow, lets you change the connections, and exports a valid YAML file again. It runs only in the browser and has no backend.

![The editor showing multisource_fusion.yaml with six nodes and two junction dots](docs/screenshot.jpg)

[Watch the demo video](https://www.youtube.com/watch?v=9rdDhfKlfck) (2 minutes)

## Run it

You need Node.js 22.12 or newer.

```
npm install
npm run dev
```

Then open the address it prints, usually `http://localhost:5173`. It starts with `multisource_fusion.yaml`.

## What it does

- It draws every node as a box. Nodes with `join_mode: ANY` have an ANY badge.
- It draws every hyperedge as one dot with its own color. All sources lead to the dot, and the dot leads to all destinations.
- You can add and remove sources and destinations, and undo each change.
- It refuses a change that Ararat would not accept, and tells you why.
- Comments, key order and all other fields stay in the file. A file you did not change is exported exactly as it was.
- Before you download, it shows which connections and which lines changed.
- It opens all six example workflows from Ararat, including the ones with loops.
- You can mark a node as failed and see which other nodes would be blocked.

| To do this | Mouse | Keyboard |
| --- | --- | --- |
| Add a source | Drag from a box to a dot | Tab to the box, press C, Tab to the dot, press C |
| Add a destination | Drag from a dot to a box | Tab to the dot, press C, Tab to the box, press C |
| Remove a connection | Pull the end of the line off the box | Tab to the line, press Delete |
| Mark a node as failed | Click the box | Tab to the box, press F |
| Undo | Undo button | Ctrl+Z |

## How it works

The YAML text is the only thing the app stores. The drawing is always made from it.

```
YAML text -> check and read -> layout -> canvas
    ^                                      |
    +------- change one connection <-------+
```

Each change edits one list inside the parsed YAML document and writes the text again. The new text is then checked with the same rules as Ararat. Undo goes back to the previous text.

It is built with React, TypeScript, Vite, [React Flow](https://reactflow.dev) and the [yaml](https://eemeli.org/yaml/) package.

## Connecting it to a running Ararat

This demo does not call the API. This is how I would connect it.

**`GET /topology`** would show the live state on the canvas.

- The editor asks for it every one or two seconds and colors each node by its `status`, matched by ID.
- The response does not contain `platform`, `image` or `json_fields`, so the YAML file stays the main copy.
- A 503 means the data is not available right now. The editor keeps the last picture and tries again.

**`POST /hotswap`** would send the changed connections.

- It replaces the full list of hyperedges, so the editor always sends all of them. It cannot change nodes.
- A missing `is_feedback` stays missing, so Ararat can find the loop itself. `until` and `max_rounds` are sent back, or the loop would lose its goal.
- A 400 contains the reason, and the editor shows it in the message bar.

The API sends no CORS headers, so a page from another address cannot call it directly. I would put a small server between the editor and Ararat. It would forward both calls and keep the API token out of the browser.

## Tests

```
npm test
```

This runs 93 tests. It also writes 322 edited files to `exports/`. A Python script then reads them with PyYAML, compares them with the canvas, and runs Ararat's own hot-swap and loop checks on them. It needs PyYAML and a clone of Ararat:

```
git clone https://github.com/KathiraveluLab/Ararat.git ../Ararat
python scripts/check_exports.py ../Ararat
```

All 322 files were also read by Ararat's Mojo parser at commit `cbc2f6b`, with the same connections as on the canvas. Three edited workflows were run there with the in-memory backend, and every node completed.

Not tested: the Neo4j backend, a run of `neuromodulation.yaml` (it needs Docker), touch screens and screen readers.

## Limits

- You cannot add nodes or new hyperedges, or move the boxes.
- After a change, the spacing of other lines can change too. The data and the comments stay the same.
- A comment on the same line as a removed entry is removed with it.
- Lists shared through a YAML anchor have to be changed by hand.
- The app checks the connections, not the data. A service can still fail if it gets input it does not understand.
- Reloading the page loses your changes.

## AI use

**AI-Developed.**

I designed the system, I chose the features, the tech stack, the rules for refused edits and what stays out of scope. I also decided that the editor changes the YAML document in place, so comments and unknown fields are kept.

Claude Code wrote the code, the tests and this README from my design. It also chose the details, such as how the code is split into files and how undo works.

## License of the example files

The files in `workflows/` are copied from [KathiraveluLab/Ararat](https://github.com/KathiraveluLab/Ararat) without changes. They are under the Apache License 2.0, see [workflows/LICENSE](workflows/LICENSE).
