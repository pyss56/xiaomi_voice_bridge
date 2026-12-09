#!/usr/bin/env node
/**
 * 发版脚本：bump 版本 -> commit -> push -> 等 GitHub Release 真的出现 -> 可选刷新 HA Marketplace。
 *
 * 背景：仓库有 Release 后，Home Assistant Marketplace 按语义化版本比较，
 * 所以「只推代码不改版本」不会产生新 Release，也就不会有更新提示。
 *
 * 用法：
 *   node scripts/release.mjs                      # patch 递增 1.1.3 -> 1.1.4
 *   node scripts/release.mjs --minor              # 1.2.0
 *   node scripts/release.mjs --major              # 2.0.0
 *   node scripts/release.mjs --set 2.0.0          # 指定版本
 *   node scripts/release.mjs --notes "修复xxx"     # 写进 commit message
 *   node scripts/release.mjs --dry-run            # 只打印将要做什么
 *   node scripts/release.mjs --no-wait            # push 后不等 Release（不推荐）
 *
 * 版本号约定（完整版见 README「发布流程 → 版本号约定」）：
 *   - patch(z)：修 bug、改文案、内部整理、安全修补 —— 安全修复单独发 patch，
 *     不攒进下一个功能批次；
 *   - minor(y)：一批新功能，本项目里基本是一种新配置条目或一条新服务链，
 *     功能攒批发一个 minor，别做一半发一次；
 *   - major(x)：不兼容变更（条目字段改名/语义变化、服务参数含义变化、需用户迁移）。
 *   同一版本号只发一次；已发布版本要改内容时删 Release + 删 tag 后重推，
 *   让工作流按同一个号重建，而不是 --set 复用旧号。
 *
 * 可选 HA 联动（默认关闭，需要环境变量，脚本本身不含任何内网地址/凭据）：
 *   HA_URL=http://homeassistant.local:8123 HA_TOKEN_FILE=C:/path/token.md \
 *     node scripts/release.mjs --ha              # 刷新 Marketplace 并报告是否有更新
 *   node scripts/release.mjs --ha --install      # 顺便安装到 HA（安装后需重启 HA 生效）
 *
 * 退出码：0 成功；1 前置检查失败；2 推送失败；3 等待 Release 超时；4 HA 联动失败
 */
import { spawnSync } from 'node:child_process';
import { readFileSync, writeFileSync } from 'node:fs';
import { dirname, join, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';

const REPO_ROOT = resolve(dirname(fileURLToPath(import.meta.url)), '..');
const MANIFEST = join(REPO_ROOT, 'custom_components', 'xiaomi_voice_bridge', 'manifest.json');
const DOMAIN = 'xiaomi_voice_bridge';

const argv = process.argv.slice(2);
const flag = (name) => argv.includes(`--${name}`);
const opt = (name, fallback = null) => {
  const i = argv.indexOf(`--${name}`);
  return i >= 0 && argv[i + 1] && !argv[i + 1].startsWith('--') ? argv[i + 1] : fallback;
};

const DRY_RUN = flag('dry-run');
const NO_WAIT = flag('no-wait');
const WITH_HA = flag('ha');
const WITH_INSTALL = flag('install');
const NOTES = opt('notes', '');
const SET_VERSION = opt('set');
const BUMP = flag('major') ? 'major' : flag('minor') ? 'minor' : opt('bump', 'patch');
const BRANCH = opt('branch', 'main');

function fail(code, msg) {
  console.error(`\n✗ ${msg}`);
  process.exit(code);
}

function git(args, { allowFail = false } = {}) {
  const r = spawnSync('git', ['-C', REPO_ROOT, ...args], { encoding: 'utf8' });
  const out = `${r.stdout || ''}${r.stderr || ''}`.trim();
  if (r.status !== 0 && !allowFail) fail(1, `git ${args.join(' ')} 失败：\n${out}`);
  return { ok: r.status === 0, out };
}

function bumpVersion(current, kind) {
  const m = current.match(/^(\d+)\.(\d+)\.(\d+)$/);
  if (!m) fail(1, `manifest.json 的 version "${current}" 不是 x.y.z 格式，请用 --set 指定`);
  let [, major, minor, patch] = m.map(Number);
  if (kind === 'major') return `${major + 1}.0.0`;
  if (kind === 'minor') return `${major}.${minor + 1}.0`;
  if (kind === 'patch') return `${major}.${minor}.${patch + 1}`;
  fail(1, `未知的递增类型 "${kind}"，可用 patch|minor|major`);
}

// ---------- 1. 前置检查 ----------
const branch = git(['rev-parse', '--abbrev-ref', 'HEAD']).out;
if (branch !== BRANCH) fail(1, `当前分支是 ${branch}，发版只允许在 ${BRANCH} 上（可用 --branch 覆盖）`);

const dirty = git(['status', '--porcelain']).out;
if (dirty) fail(1, `工作区不干净，先提交或 stash：\n${dirty}`);

const remoteUrl = git(['remote', 'get-url', 'origin']).out;
const ownerRepo = (remoteUrl.match(/github\.com[:/]+([^/]+)\/([^/.]+)/) || []).slice(1).join('/');
if (!ownerRepo || !ownerRepo.includes('/')) fail(1, `无法从 origin 解析 owner/repo：${remoteUrl}`);

const manifest = JSON.parse(readFileSync(MANIFEST, 'utf8'));
const current = manifest.version;
const next = SET_VERSION || bumpVersion(current, BUMP);
if (next === current) fail(1, `目标版本与当前版本相同（${current}）`);

const token = (() => {
  const r = spawnSync('git', ['credential', 'fill'], {
    input: 'protocol=https\nhost=github.com\n\n',
    encoding: 'utf8',
  });
  return (r.stdout || '')
    .split('\n')
    .map((l) => (l.match(/^password=(.*)$/) || [])[1])
    .find(Boolean);
})();
if (!token) fail(1, '取不到 GitHub 凭据（git credential fill），无法查询 Actions/Release');

console.log(`仓库     ${ownerRepo}`);
console.log(`分支     ${branch}`);
console.log(`版本     ${current} -> ${next}`);
if (DRY_RUN) {
  console.log('\n--dry-run：只做检查，未修改任何文件、未推送。');
  process.exit(0);
}

// ---------- 2. 改版本并提交 ----------
manifest.version = next;
writeFileSync(MANIFEST, `${JSON.stringify(manifest, null, 2)}\n`);

git(['add', 'custom_components/xiaomi_voice_bridge/manifest.json']);
const commitMsg = `Release ${next}${NOTES ? `: ${NOTES}` : ''}`;
const commit = git(['commit', '-m', commitMsg]);
console.log(`\n✓ 已提交 ${commit.out.split('\n')[0]}`);

// ---------- 3. 推送（重试吸收代理抖动） ----------
let pushed = false;
for (let i = 1; i <= 3 && !pushed; i += 1) {
  const r = git(['push', 'origin', `HEAD:${BRANCH}`], { allowFail: true });
  if (r.ok) {
    pushed = true;
    break;
  }
  console.log(`  push 第 ${i} 次失败：${r.out.split('\n').slice(-1)[0]}`);
  if (i < 3) await new Promise((s) => setTimeout(s, 3000));
}
if (!pushed) fail(2, `推送失败，版本已改为 ${next} 且已本地提交。修好网络后手动 git push，或 git reset --hard HEAD~1 回滚。`);
console.log(`✓ 已推送 ${branch}`);

if (NO_WAIT) {
  console.log(`\n--no-wait：已跳过 Release 等待。稍后在 https://github.com/${ownerRepo}/actions 查看。`);
  process.exit(0);
}

// ---------- 4. 等 Release 出现 ----------
const api = (path) =>
  fetch(`https://api.github.com/repos/${ownerRepo}${path}`, {
    headers: {
      Authorization: `Bearer ${token}`,
      Accept: 'application/vnd.github+json',
      'X-GitHub-Api-Version': '2022-11-28',
      'User-Agent': 'xiaomi-voice-bridge-release',
    },
  });

console.log(`\n等待 Actions 创建 Release ${next} …`);
let release = null;
for (let i = 0; i < 36 && !release; i += 1) {
  await new Promise((s) => setTimeout(s, 5000));
  const res = await api(`/releases/tags/${next}`);
  if (res.ok) release = await res.json();
  else process.stdout.write('.');
}
if (!release) {
  const runs = await api('/actions/runs?per_page=3').then((r) => (r.ok ? r.json() : { workflow_runs: [] }));
  console.error('\n✗ 3 分钟内没等到 Release。最近的工作流运行：');
  for (const w of runs.workflow_runs || []) console.error(`  ${w.name} ${w.status}/${w.conclusion} ${w.html_url}`);
  process.exit(3);
}
if (release.draft || release.prerelease) {
  fail(3, `Release ${next} 是 draft/prerelease，Marketplace 不会识别：${release.html_url}`);
}
console.log(`\n✓ Release 已发布：${release.html_url}`);

// ---------- 5. 可选：HA Marketplace ----------
if (!WITH_HA) {
  console.log('\n下一步：在 HA 的 Marketplace 里点刷新即可看到更新（后台最多 48h 也会自动刷）。');
  process.exit(0);
}

const HA_URL = (process.env.HA_URL || '').replace(/\/+$/, '');
const HA_TOKEN = process.env.HA_TOKEN || (process.env.HA_TOKEN_FILE ? (readFileSync(process.env.HA_TOKEN_FILE, 'utf8').match(/eyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+/) || [])[0] : '');
if (!HA_URL || !HA_TOKEN) fail(4, '--ha 需要环境变量 HA_URL 和 HA_TOKEN（或 HA_TOKEN_FILE）');

const wsUrl = `${HA_URL.replace(/^http/, 'ws')}/api/websocket`;
const ws = new WebSocket(wsUrl);
let msgId = 1;
const pending = new Map();
const send = (type, extra = {}) => {
  const id = msgId++;
  ws.send(JSON.stringify({ id, type, ...extra }));
  return new Promise((r) => pending.set(id, r));
};

const haResult = await new Promise((resolvePromise, rejectPromise) => {
  const timer = setTimeout(() => rejectPromise(new Error('连接 HA WebSocket 超时')), 30000);
  ws.addEventListener('error', () => rejectPromise(new Error(`连不上 ${wsUrl}`)));
  ws.addEventListener('message', async (ev) => {
    const msg = JSON.parse(ev.data);
    if (msg.type === 'auth_required') return ws.send(JSON.stringify({ type: 'auth', access_token: HA_TOKEN }));
    if (msg.type === 'auth_invalid') return rejectPromise(new Error('HA token 无效'));
    if (msg.type === 'auth_ok') {
      try {
        clearTimeout(timer);
        const list = await send('marketplace/repositories/list');
        const rows = list.success ? list.result || [] : [];
        const hit = rows.find((r) => (r.full_name || '').toLowerCase() === ownerRepo.toLowerCase());
        if (!hit) return resolvePromise({ missing: true });
        await send('marketplace/repository/refresh', { repository: hit.id });
        if (WITH_INSTALL) await send('marketplace/repository/install', { repository: hit.id });
        const info = await send('marketplace/repository/info', { repository_id: hit.id });
        resolvePromise({ info: info.success ? info.result : null });
      } catch (e) {
        rejectPromise(e);
      }
      return;
    }
    if (msg.id && pending.has(msg.id)) {
      pending.get(msg.id)(msg);
      pending.delete(msg.id);
    }
  });
}).catch((e) => fail(4, `HA 联动失败：${e.message}`));
ws.close();

if (haResult.missing) {
  console.log(`\n! HA 里没有找到仓库 ${ownerRepo}，请先在 Marketplace 添加为 Integration。`);
  process.exit(4);
}
const d = haResult.info || {};
console.log(`\nHA 状态  installed=${d.installed_version || '-'}  available=${d.available_version || '-'}  pending_upgrade=${d.pending_upgrade}  status=${d.status}`);
if (WITH_INSTALL) {
  console.log('已安装到 HA：需要重启 Home Assistant 才会加载新代码。');
} else if (d.pending_upgrade) {
  console.log('Marketplace 已显示有更新，去「设置 → 系统 → 更新」安装即可。');
}
process.exit(0);
