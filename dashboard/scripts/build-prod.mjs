// Production build with the cloud (public) values from deploy-env/.env baked in.
// Supports BRAND=lilos (defaults to kaiser) to build separate white-labeled Workers against the same Supabase DB.
import { existsSync, renameSync, copyFileSync, rmSync, readFileSync, appendFileSync, writeFileSync } from 'node:fs';
import { spawnSync } from 'node:child_process';

const WORKER_NAMES = {
  kaiser: 'kaiser-team-signals',
  lilos: 'lilos-growth-signals',
};

const brandKey = (process.env.BRAND || 'kaiser').toLowerCase();
const workerName = WORKER_NAMES[brandKey];
if (!workerName) {
  console.error(`Unknown BRAND="${brandKey}". Valid options: ${Object.keys(WORKER_NAMES).join(', ')}`);
  process.exit(1);
}

const src = 'deploy-env/.env';
if (!existsSync(src)) { console.error('Missing dashboard/deploy-env/.env (see DEPLOY.md).'); process.exit(1); }
if (readFileSync(src, 'utf8').includes('127.0.0.1')) { console.error('deploy-env/.env points at a local URL; refusing to build for production.'); process.exit(1); }

const hadEnv = existsSync('.env');
const restore = () => { rmSync('.env', { force: true }); if (hadEnv) renameSync('.env.local-backup', '.env'); };
if (hadEnv) renameSync('.env', '.env.local-backup');
process.on('exit', restore);
for (const sig of ['SIGINT', 'SIGTERM']) process.on(sig, () => process.exit(130));

copyFileSync(src, '.env');
appendFileSync('.env', `\nPUBLIC_BRAND=${brandKey}\n`);
console.log(`Building production bundle for brand="${brandKey}" -> worker="${workerName}"`);

spawnSync('node', ['scripts/copy-maplibre-worker.mjs'], { stdio: 'inherit' });
const r = spawnSync('npx', ['astro', 'build'], { stdio: 'inherit' });
if ((r.status ?? 1) !== 0) process.exit(r.status ?? 1);

const generatedWrangler = 'dist/server/wrangler.json';
if (existsSync(generatedWrangler)) {
  const cfg = JSON.parse(readFileSync(generatedWrangler, 'utf8'));
  cfg.name = workerName;
  writeFileSync(generatedWrangler, JSON.stringify(cfg, null, 2));
}
process.exit(0);
