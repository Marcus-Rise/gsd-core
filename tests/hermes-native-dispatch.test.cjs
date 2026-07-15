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

const hermesCapability = JSON.parse(
  fs.readFileSync(path.join(__dirname, '..', 'capabilities', 'hermes', 'capability.json'), 'utf8'),
);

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

  test('converter projects Agent/Task onto delegate_task with fail-closed named-role loading', () => {
    assert.equal(typeof conversion.convertClaudeCommandToHermesSkill, 'function');

    const rendered = conversion.convertClaudeCommandToHermesSkill(
      sourceSkill(),
      'gsd-plan-phase',
      'hermes',
      ['plan-phase'],
    );

    assert.match(rendered, /<hermes_skill_adapter>/);
    assert.match(rendered, /delegate_task/);
    assert.match(rendered, /subagent_type/);
    assert.match(rendered, /HERMES_HOME/);
    assert.match(rendered, /\.hermes\/agents/);
    assert.match(rendered, /fail closed/i);
    assert.match(rendered, /stop (?:the )?current\s+turn/i);
    assert.match(rendered, /wait for (?:the )?completion/i);
    assert.match(rendered, /allowed-tools:\s+[\s\S]*- read_file[\s\S]*- terminal[\s\S]*- delegate_task[\s\S]*- clarify/);
    assert.match(rendered, /model.*inherit/i);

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
    assert.match(installed, /delegate_task/);
  });

  test('user-facing global and local installs provide named-role context assets', (t) => {
    for (const scope of ['global', 'local']) {
      const { configDir, root } = runMinimalInstall({ runtime: 'hermes', scope });
      t.after(() => cleanup(root));
      const planner = path.join(configDir, 'agents', 'gsd-planner.md');
      assert.ok(fs.existsSync(planner), `${scope} install must provide ${planner}`);
      assert.match(fs.readFileSync(planner, 'utf8'), /planner/i);
    }
  });
});
