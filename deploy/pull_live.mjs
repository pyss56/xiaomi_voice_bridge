/**
 * 拉取 NAS 上 HA 集成的线上运行文件，并与本仓库源码做 md5 一致性校验。
 *
 * 定位：只读「部署侧一致性校验工具」，不是源码同步工具。
 * 同步方向永远是「本仓库 -> NAS HA 组件目录」；本脚本只用于事后核对，
 * 绝不反向覆盖仓库文件。快照输出在 deploy/snapshots/current/（已 gitignore）。
 *
 * 用法：node deploy/pull_live.mjs
 * 依赖：d:/project/chat_bridge/network/nas/nas_ssh.mjs（NAS SSH 凭据，不入库）
 */
import { runOnNas } from 'file:///d:/project/chat_bridge/network/nas/nas_ssh.mjs';
import fs from 'fs';
import path from 'path';
import crypto from 'crypto';
import { fileURLToPath } from 'node:url';

const HERE = path.dirname(fileURLToPath(import.meta.url));
const REPO = path.resolve(HERE, '..');
const SRC_DIR = '/volume1/docker/service/homeassist/data/custom_components/xiaomi_voice_bridge';
const OUT_DIR = path.join(HERE, 'snapshots', 'current');
const REPO_DIR = path.join(REPO, 'custom_components', 'xiaomi_voice_bridge');
const md5 = buf => crypto.createHash('md5').update(buf).digest('hex');
const isSource = name => /\.(py|json|yaml|yml)$/.test(name)
  && !/__pycache__|\.bak|_t\d?\.py$|^local_site\.py$/.test(name);

const listCmd = `cd ${SRC_DIR} && find . -type f \\( -name '*.py' -o -name '*.json' -o -name '*.yaml' \\) ! -path '*/__pycache__/*' ! -name '*.bak*' | sed 's|^\\./||' | sort`;
const listOut = await runOnNas(listCmd, { sudo: true, timeout: 60000 });
const names = listOut.split(/\r?\n/).map(s => s.trim()).filter(n => n && isSource(n) && !n.includes('..'));
if (!names.length) {
  console.error('未获取到线上文件清单，请检查 NAS 连接或组件目录：' + SRC_DIR);
  process.exit(1);
}

const cmd = `cd ${SRC_DIR} && for f in ${names.join(' ')}; do printf "===FILE:%s===\\n" "$f"; base64 -w0 "$f"; echo; done`;
const out = await runOnNas(cmd, { sudo: true, timeout: 120000 });
const parts = out.split(/===FILE:([^=\r\n]+)===\r?\n/);
const live = new Map();
for (let i = 1; i < parts.length; i += 2) {
  const name = parts[i].trim();
  const b64 = (parts[i + 1] || '').split(/\r?\n/).map(s => s.trim())
    .filter(s => /^[A-Za-z0-9+/=]+$/.test(s)).pop() || '';
  const buf = Buffer.from(b64, 'base64');
  if (!buf.length) continue;
  const dst = path.join(OUT_DIR, name);
  fs.mkdirSync(path.dirname(dst), { recursive: true });
  fs.writeFileSync(dst, buf);
  live.set(name, md5(buf));
}

const repoFiles = new Map();
function walk(dir, rel = '') {
  for (const ent of fs.readdirSync(dir, { withFileTypes: true })) {
    const r = rel ? rel + '/' + ent.name : ent.name;
    if (ent.isDirectory()) {
      if (ent.name === '__pycache__') continue;
      walk(path.join(dir, ent.name), r);
    } else if (isSource(ent.name)) {
      repoFiles.set(r, md5(fs.readFileSync(path.join(dir, ent.name))));
    }
  }
}
walk(REPO_DIR);

let match = 0, diff = 0;
for (const [name, h] of live) {
  const r = repoFiles.get(name);
  if (r === h) match++;
  else {
    diff++;
    console.log((r ? 'DIFF      ' : 'ONLY_LIVE ') + name + '  live=' + h + (r ? ' repo=' + r : ''));
  }
}
for (const name of repoFiles.keys()) {
  if (!live.has(name)) console.log('ONLY_REPO ' + name);
}
console.log(`\n线上 ${live.size} 个文件，仓库 ${repoFiles.size} 个文件：一致 ${match}，差异 ${diff}`);
console.log('只读快照：' + OUT_DIR + '（不入库，不反向修改源码）');
