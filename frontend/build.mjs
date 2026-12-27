// Build public browser assets from the pinned npm lock, never from runtime CDN URLs.
import {mkdirSync, copyFileSync, readdirSync, readFileSync, writeFileSync, rmSync} from 'node:fs';
import {dirname, join, relative, resolve} from 'node:path';
import {fileURLToPath} from 'node:url';
import {execFileSync} from 'node:child_process';

const here = dirname(fileURLToPath(import.meta.url));
const root = resolve(here, '..');
const modules = join(here, 'node_modules');
const out = join(root, 'static', 'vendor');
const staging = join(root, 'static', '.vendor-build');
rmSync(staging, {recursive: true, force: true});
mkdirSync(staging, {recursive: true});

function copy(source, destination) {
    const target = join(staging, destination);
    mkdirSync(dirname(target), {recursive: true});
    copyFileSync(join(modules, source), target);
}
function directory(source, destination, accept) {
    const absolute = join(modules, source);
    function walk(dir) {
        for (const entry of readdirSync(dir, {withFileTypes: true})) {
            const full = join(dir, entry.name);
            if (entry.isDirectory()) walk(full);
            else if (entry.isFile() && accept(entry.name)) {
                copy(relative(modules, full), join(destination, relative(absolute, full)));
            }
        }
    }
    walk(absolute);
}
copy('bootstrap/dist/css/bootstrap.min.css', 'bootstrap/bootstrap.min.css');
copy('bootstrap/dist/js/bootstrap.bundle.min.js', 'bootstrap/bootstrap.bundle.min.js');
copy('bootstrap-icons/font/bootstrap-icons.css', 'bootstrap-icons/bootstrap-icons.css');
directory('bootstrap-icons/font/fonts', 'bootstrap-icons/fonts', name => /\.woff2?$/.test(name));
copy('@fortawesome/fontawesome-free/css/all.min.css', 'fontawesome/css/all.min.css');
directory('@fortawesome/fontawesome-free/webfonts', 'fontawesome/webfonts', name => /\.(woff2?|ttf)$/.test(name));
copy('chart.js/dist/chart.umd.min.js', 'chart/chart.umd.min.js');
copy('socket.io-client/dist/socket.io.min.js', 'socketio/socket.io.min.js');
copy('alpinejs/dist/cdn.min.js', 'alpine/alpine.min.js');
// Both diagram views use the same maintained standalone bundle (includes DataSet).
copy('vis-network/standalone/umd/vis-network.min.js', 'vis/vis-network.min.js');
copy('vis-network/styles/vis-network.min.css', 'vis/vis-network.min.css');
directory('vis-network/dist/img', 'vis/img', name => /\.png$/.test(name));
copy('mermaid/dist/mermaid.min.js', 'mermaid/mermaid.min.js');
directory('mermaid/dist/chunks', 'mermaid/chunks', name => /\.(m?js|css|woff2?|json)$/.test(name));
directory('mermaid/dist/fonts', 'mermaid/fonts', name => /\.(woff2?|json)$/.test(name));

// Compile only the active KKM views and scripts; no browser-side compiler/eval.
execFileSync(process.execPath, [
    join(modules, 'tailwindcss/lib/cli.js'), '-i', join(here, 'tailwind.css'),
    '-o', join(staging, 'tailwind.css'), '--minify',
    '--content', 'templates/kkm/*.html,templates/kkm/components/*.html,static/kkm/js/*.js,templates/chat/_global_alerts.html',
], {cwd: root, stdio: 'inherit'});

const manifest = JSON.parse(readFileSync(join(here, 'package.json'), 'utf8'));
const licenses = join(staging, 'licenses');
mkdirSync(licenses);
for (const [name, version] of Object.entries(manifest.dependencies)) {
    const dir = join(modules, name);
    const metadata = JSON.parse(readFileSync(join(dir, 'package.json'), 'utf8'));
    if (metadata.version !== version) throw new Error('Locked dependency version mismatch: ' + name);
    const prefix = name.replaceAll('/', '_').replaceAll('@', '');
    for (const file of readdirSync(dir).filter(item => /^(license|notice|copying)([.-]|$)/i.test(item))) {
        copy(join(name, file), join('licenses', prefix + '-' + file));
    }
}
copyFileSync(join(here, 'alpine-LICENSE.md'), join(licenses, 'alpinejs-LICENSE.md'));
writeFileSync(join(licenses, 'dependencies.json'), JSON.stringify(manifest.dependencies, null, 2) + '\n');
rmSync(out, {recursive: true, force: true});
const {renameSync} = await import('node:fs');
renameSync(staging, out);
console.log('Pinned local browser assets built.');
