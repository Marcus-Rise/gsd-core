'use strict';

/**
 * Hermes-native dispatch projection.
 *
 * The installed SKILL.md text is the runtime contract Hermes reads, so these
 * tests intentionally exercise the generated text rather than an implementation
 * detail. GSD source workflows remain host-neutral and may mention Agent()/Task();
 * the Hermes skill adapter must teach the host to project those calls onto its
 * real delegate_task tool without silently collapsing named roles inline.
 */

const { describe, test, beforeEach, afterEach } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');

const conversion = require('../gsd-core/bin/lib/runtime-artifact-conversion.cjs');
const { installRuntimeArtifacts } = require('../gsd-core/bin/lib/install-engine.cjs');
const { loadSkillsManifest, resolveProfile } = require('../gsd-core/bin/lib/install-profiles.cjs');
const { cleanup } = require('./helpers.cjs');
const { runMinimalInstall } = require('./helpers/install-shared.cjs');

const ROOT = path.join(__dirname, '..');
const hermesCapability = JSON.parse(
  fs.readFileSync(path.join(ROOT, 'capabilities', 'hermes', 'capability.json'), 'utf8'),
);

function markdownFiles(root) {
  if (!fs.existsSync(root)) return [];
  return fs.readdirSync(root, { withFileTypes: true }).flatMap((entry) => {
    const absolute = path.join(root, entry.name);
    if (entry.isDirectory()) return markdownFiles(absolute);
    return entry.isFile() && entry.name.endsWith('.md') ? [absolute] : [];
  });
}

function canonicalRoleNames() {
  return fs.readdirSync(path.join(ROOT, 'agents'))
    .filter((name) => /^gsd-[a-z0-9-]+\.md$/.test(name))
    .sort();
}

function referencedRoleNames() {
  const roots = [
    path.join(ROOT, 'commands', 'gsd'),
    path.join(ROOT, 'gsd-core', 'workflows'),
    path.join(ROOT, 'gsd-core', 'templates'),
    path.join(ROOT, 'agents'),
  ];
  const roles = new Set();
  const pattern = /subagent_type\s*=\s*["'](gsd-[a-z0-9-]+)["']/g;
  for (const file of roots.flatMap(markdownFiles)) {
    const content = fs.readFileSync(file, 'utf8');
    for (const match of content.matchAll(pattern)) roles.add(`${match[1]}.md`);
  }
  return [...roles].sort();
}

function sourceSkill() {
  return [
    '---',
    'name: gsd:plan-phase',
    'description: Plan a phase with independent roles',
    'allowed-tools:',
    '  - Read',
    '  - Bash',
    '  - Agent',
    '  - AskUserQuestion',
    '---',
    '',
    'Run the workflow, which contains:',
    'Agent(subagent_type="gsd-planner", prompt="Plan phase 1", model="inherit")',
    'Write canonical lifecycle state to .planning/PLAN.md.',
    '',
  ].join('\n');
}

describe('Hermes native dispatch adapter', () => {
  test('capability selects the Hermes-specific skill converter for both scopes', () => {
    for (const scope of ['global', 'local']) {
      const skills = hermesCapability.runtime.artifactLayout[scope]
        .filter((entry) => entry.kind === 'skills');
      assert.equal(skills.length, 1);
      assert.equal(skills[0].converter, 'convertClaudeCommandToHermesSkill');
    }
  });

  test('capability advertises the dispatch surface supplied by the native plugin', () => {
    const dispatch = hermesCapability.runtime.hostIntegration.dispatch;
    assert.equal(dispatch.namedDispatch, true);
    assert.equal(dispatch.nested, true);
    assert.equal(dispatch.maxDepth, -1);
    assert.equal(dispatch.subagentToolkit, 'full');
    assert.equal(dispatch.background, false);
    assert.equal(dispatch.backgroundDispatch, false);
    assert.equal(hermesCapability.runtime.hostIntegration.modelMode, 'passive');
    assert.match(hermesCapability.description, /gsd_delegate_task/);
  });

  test('converter projects Agent/Task onto gsd_delegate_task with tiered recursive dispatch', () => {
    assert.equal(typeof conversion.convertClaudeCommandToHermesSkill, 'function');

    const rendered = conversion.convertClaudeCommandToHermesSkill(
      sourceSkill(),
      'gsd-plan-phase',
      'hermes',
      ['plan-phase'],
    );

    assert.match(rendered, /<hermes_skill_adapter>/);
    assert.match(rendered, /gsd_delegate_task/);
    assert.match(rendered, /subagent_type/);
    assert.match(rendered, /HERMES_HOME/);
    assert.match(rendered, /\.hermes\/agents/);
    assert.match(rendered, /fail closed/i);
    assert.match(rendered, /blocking/i);
    assert.match(rendered, /allowed-tools:\s+[\s\S]*- read_file[\s\S]*- terminal[\s\S]*- gsd_delegate_task[\s\S]*- clarify/);
    assert.match(rendered, /pass[\s\S]{0,100}model[\s\S]{0,100}gsd_delegate_task/i);
    assert.match(rendered, /inherit[\s\S]{0,100}omit[\s\S]{0,100}model/i);
    assert.match(rendered, /never\s+truncate/i);
    assert.match(rendered, /total agent/i);
    assert.match(rendered, /bounded concurr/i);
    assert.match(rendered, /nested/i);
    assert.match(rendered, /adapter contract[\s\S]{0,100}role prompt/i);

    // The source body stays intact. Projection is an explicit runtime contract,
    // not a fragile regex rewrite of 200+ workflow call sites.
    assert.match(rendered, /Agent\(subagent_type="gsd-planner"/);
    assert.match(rendered, /\.planning\/PLAN\.md/);
    assert.doesNotMatch(rendered, /\.hermes\/planning/);
  });
});

describe('Hermes installed-skill dispatch contract', () => {
  let tmpDir;

  beforeEach(() => {
    tmpDir = fs.mkdtempSync(path.join(os.tmpdir(), 'gsd-hermes-dispatch-'));
  });

  afterEach(() => cleanup(tmpDir));

  test('real install path emits the adapter into SKILL.md', () => {
    const srcDir = path.join(tmpDir, 'src', 'commands', 'gsd');
    fs.mkdirSync(srcDir, { recursive: true });
    fs.writeFileSync(path.join(srcDir, 'plan-phase.md'), sourceSkill());

    const configDir = path.join(tmpDir, 'hermes-home');
    fs.mkdirSync(configDir, { recursive: true });
    fs.writeFileSync(path.join(configDir, '.gsd-source'), srcDir);

    const manifest = loadSkillsManifest();
    const profile = resolveProfile({ modes: [], manifest });
    installRuntimeArtifacts('hermes', configDir, 'global', profile);

    const installed = fs.readFileSync(
      path.join(configDir, 'skills', 'gsd', 'gsd-plan-phase', 'SKILL.md'),
      'utf8',
    );
    assert.match(installed, /<hermes_skill_adapter>/);
    assert.match(installed, /gsd_delegate_task/);
  });

  test('user-facing global and local installs provide the complete named-role inventory', (t) => {
    const canonical = canonicalRoleNames();
    const referenced = referencedRoleNames();
    assert.ok(canonical.length > 1, 'expected a non-trivial canonical role inventory');
    assert.deepEqual(
      referenced.filter((name) => !canonical.includes(name)),
      [],
      'every literal workflow role must have a canonical source prompt',
    );

    for (const scope of ['global', 'local']) {
      const { configDir, root } = runMinimalInstall({ runtime: 'hermes', scope });
      t.after(() => cleanup(root));
      const installed = fs.readdirSync(path.join(configDir, 'agents'))
        .filter((name) => /^gsd-[a-z0-9-]+\.md$/.test(name))
        .sort();
      assert.deepEqual(installed, canonical, `${scope} install must provide every canonical GSD role`);
      for (const role of referenced) {
        assert.ok(installed.includes(role), `${scope} install must provide referenced role ${role}`);
      }
    }
  });
});
