// Run once per deck in the worker's private temporary directory.
"use strict";
const fs = require("node:fs");
const path = require("node:path");

async function render() {
  const { PresentationFile, FileBlob } = require("@oai/artifact-tool");
  const [input, output, count] = process.argv.slice(2);
  const deck = await PresentationFile.importPptx(await FileBlob.load(input));
  if (deck.slides.items.length !== Number(count)) throw new Error("slide count");
  let index = 0;
  for (const slide of deck.slides.items) {
    const png = await deck.export({ slide, format: "png", scale: 1 });
    fs.writeFileSync(path.join(output, `full-${++index}.png`), Buffer.from(await png.arrayBuffer()));
  }
}

render().catch(error => {
  // Do not include file content, local paths or model inputs in diagnostics.
  process.exitCode = error.code === "MODULE_NOT_FOUND" ? 2 : 1;
});
