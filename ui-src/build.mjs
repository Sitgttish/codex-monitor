import { build } from 'esbuild';
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const entryFile = path.join(__dirname, 'src', 'main.ts');
const cssFile = path.join(__dirname, 'src', 'styles.css');
const templateFile = path.join(__dirname, 'index.html');
const outDir = path.resolve(__dirname, '..', 'ui');
const outHtml = path.join(outDir, 'app.html');

const result = await build({
  entryPoints: [entryFile],
  bundle: true,
  format: 'esm',
  platform: 'browser',
  target: ['es2022'],
  minify: true,
  write: false,
  logLevel: 'info',
});

const jsBundle = result.outputFiles[0].text;
const cssRaw = fs.readFileSync(cssFile, 'utf8');
const template = fs.readFileSync(templateFile, 'utf8');

// Avoid accidental closing script tag inside inlined JS
const safeJs = jsBundle.replace(/<\/script>/gi, '<\\/script>');
const finalHtml = template
  .replace('/*__INLINE_CSS__*/', () => cssRaw)
  .replace('/*__INLINE_JS__*/', () => safeJs);

fs.mkdirSync(outDir, { recursive: true });
fs.writeFileSync(outHtml, finalHtml, 'utf8');

const sizeKb = (Buffer.byteLength(finalHtml, 'utf8') / 1024).toFixed(1);
console.log(`Built self-contained MCP App HTML: ${outHtml} (${sizeKb} KB)`);
