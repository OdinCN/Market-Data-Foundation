// Validate the actual built entry from disk, with no server or provider access.
import { readFile, realpath, stat } from "node:fs/promises";
import path from "node:path";

const dir = await realpath(new URL("../dist/", import.meta.url));
const html = await readFile(path.join(dir, "index.html"), "utf8");
const refs = [...html.matchAll(/\b(?:src|href)="([^"]+)"/g)].map((m) => m[1]);
if (
  !refs.some((r) => r.endsWith(".js")) ||
  !refs.some((r) => r.endsWith(".css"))
)
  throw new Error("built entry has no JavaScript or stylesheet");
for (const ref of refs) {
  const u = new URL(ref, "http://build.invalid/");
  if (u.origin !== "http://build.invalid")
    throw new Error("off-site release asset");
  const f = await realpath(path.join(dir, decodeURIComponent(u.pathname)));
  if (!f.startsWith(dir + path.sep) || !(await stat(f)).isFile())
    throw new Error("missing or misplaced release asset");
}
console.log("Verified built entry and %d local assets", refs.length);
