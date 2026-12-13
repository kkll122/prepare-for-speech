import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";
import * as esbuild from "esbuild";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const root = path.resolve(__dirname, "..");
const outDir = path.join(root, "ui_dist");
fs.mkdirSync(outDir, { recursive: true });

const built = await esbuild.build({
  entryPoints: [path.join(__dirname, "app.ts")],
  bundle: true,
  minify: true,
  format: "iife",
  platform: "browser",
  target: ["es2020"],
  legalComments: "none",
  define: { "process.env.NODE_ENV": '"production"' },
  write: false,
});

const jsCode = built.outputFiles[0].text.replace(/<\/script/gi, "<\\/script");
const htmlTpl = fs.readFileSync(path.join(__dirname, "index.html"), "utf8");
const placeholder = "/*__APP_BUNDLE_JS__*/";
if (!htmlTpl.includes(placeholder)) {
  throw new Error("Missing /*__APP_BUNDLE_JS__*/ placeholder in index.html");
}
// IMPORTANT: Use a replacer function so `$&`, `$'`, `` $` ``, `$$` inside bundled JS are never expanded!
const finalHtml = htmlTpl.replace(placeholder, () => jsCode);
if (finalHtml.includes(placeholder)) {
  throw new Error("Placeholder /*__APP_BUNDLE_JS__*/ survived into app.html!");
}
const scriptMatch = finalHtml.match(/<script>([\s\S]*?)<\/script>/);
if (!scriptMatch) {
  throw new Error("Failed to locate inline <script> block in built app.html");
}
// Hard syntax validation of the exact embedded script text
new Function(scriptMatch[1]);

const outPath = path.join(outDir, "app.html");
fs.writeFileSync(outPath, finalHtml, "utf8");
const kb = (Buffer.byteLength(finalHtml, "utf8") / 1024).toFixed(1);
console.log(`BUILT_SINGLE_FILE_MCP_APP: ${outPath} (${kb} KB, syntax verified)`);
