// For the tests: the shared drawing code (public/letters.js) as plain script text that defines `draw`, the name app.js imports it
// under. A test puts it before a slice of app.js, in node or in a page opened from disk, where a module can't be imported.
import { readFileSync } from "node:fs";

const source = readFileSync(new URL("./public/letters.js", import.meta.url), "utf8");
const names = [...source.matchAll(/^export (?:async function|function|const) (\w+)/gm)].map((m) => m[1]);
export const drawSource = `const draw = (() => {\n${source.replace(/^export /gm, "")}\nreturn { ${names.join(", ")} };\n})();\n`;
