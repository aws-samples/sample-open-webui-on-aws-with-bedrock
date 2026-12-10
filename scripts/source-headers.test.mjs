// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: MIT-0
//
// Run with: node --test scripts/source-headers.test.mjs

import assert from 'node:assert/strict';
import { test } from 'node:test';
import { copyFileSync, existsSync, mkdirSync, mkdtempSync, readFileSync, rmSync, symlinkSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { dirname, join, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';
import { spawnSync } from 'node:child_process';
import * as sourceHeaders from './source-headers.mjs';
import {
  checkTrackedFiles,
  commentPrefixFor,
  commentPrefixes,
  hasHeader,
  headerLines,
} from './source-headers.mjs';

const repo = resolve(dirname(fileURLToPath(import.meta.url)), '..');
const header = (prefix) => headerLines.map((line) => `${prefix}${line}\n`).join('');

// Git settings of whoever runs the tests (a hook, a rebase) must not point the
// temporary repositories at the real one: not for the commands run here, and
// not for the check itself, which runs git in this process.
for (const name of Object.keys(process.env)) {
  if (name.startsWith('GIT_')) delete process.env[name];
}
const env = { ...process.env };

function git(cwd, ...args) {
  const result = spawnSync('git', args, { cwd, env, encoding: 'utf8' });
  assert.equal(result.status, 0, `git ${args.join(' ')}: ${result.stderr}`);
  return result.stdout;
}

// A temporary repository that tracks `files` ({ path: text }).
function withRepo(files, run) {
  const dir = mkdtempSync(join(tmpdir(), 'source-headers-'));
  try {
    git(dir, 'init', '-q');
    for (const [path, text] of Object.entries(files)) {
      mkdirSync(dirname(join(dir, path)), { recursive: true });
      writeFileSync(join(dir, path), text);
    }
    git(dir, 'add', '-A');
    return run(dir);
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
}

const paths = (findings) => findings.map(({ path }) => path).sort();

test('the header is the first two lines, or follows a #! line', () => {
  assert.equal(hasHeader(`${header('# ')}\nimport os\n`, '# '), true);
  assert.equal(hasHeader(`#!/usr/bin/env bash\n${header('# ')}set -e\n`, '# '), true);
  assert.equal(hasHeader(header('// '), '// '), true);
  assert.equal(hasHeader(header('# ').replaceAll('\n', '\r\n'), '# '), true);
  assert.equal(hasHeader(`\uFEFF${header('// ')}`, '// '), true);
});

test('a missing, partial, late, or altered header is not a header', () => {
  const [copyright, spdx] = headerLines;
  for (const text of [
    '',
    '"""Docstring first."""\n',
    `# ${copyright}\n`,
    `# ${spdx}\n# ${copyright}\n`,
    `# ${copyright}\n\n# ${spdx}\n`,
    `\n${header('# ')}`,
    `"""Docstring first."""\n${header('# ')}`,
    `# a comment\n${header('# ')}`,
    `#!/bin/sh\n\n${header('# ')}`,
    `// ${copyright}\n// ${spdx}\n`,
    `# ${copyright}\n# SPDX-License-Identifier: Apache-2.0\n`,
    `# ${copyright.replace(' All Rights Reserved.', '')}\n# ${spdx}\n`,
    `#${copyright}\n#${spdx}\n`,
    `# ${copyright} \n# ${spdx}\n`,
  ]) {
    assert.equal(hasHeader(text, '# '), false, JSON.stringify(text));
  }
});

test('source kinds have a comment prefix; other kinds are outside the check', () => {
  assert.equal(commentPrefixFor('metering/tests/test_x.py'), '# ');
  assert.equal(commentPrefixFor('deploy.sh'), '# ');
  assert.equal(commentPrefixFor('.github/workflows/checks.yml'), '# ');
  assert.equal(commentPrefixFor('infra/lib/stack.ts'), '// ');
  assert.equal(commentPrefixFor('console/src/App.TSX'), '// ');
  assert.equal(commentPrefixFor('scripts/check.mjs'), '// ');
  assert.equal(commentPrefixFor('docs/diagrams/flow.mmd'), '%% ');
  for (const path of [
    'README.md',
    'package.json',
    'package-lock.json',
    'requirements.txt',
    'requirements.in',
    '.gitignore',
    '.env.example',
    'a.svg',
    'LICENSE',
    'index.html',
    'notes.py.bak',
  ]) {
    assert.equal(commentPrefixFor(path), undefined, path);
  }
});

test('the kinds are exactly these, each with its prefix', () => {
  assert.deepEqual(
    [...commentPrefixes].sort(),
    [
      ['.bash', '# '],
      ['.cjs', '// '],
      ['.cts', '// '],
      ['.js', '// '],
      ['.jsx', '// '],
      ['.mjs', '// '],
      ['.mmd', '%% '],
      ['.mts', '// '],
      ['.py', '# '],
      ['.sh', '# '],
      ['.ts', '// '],
      ['.tsx', '// '],
      ['.yaml', '# '],
      ['.yml', '# '],
    ],
  );
  for (const [extension, prefix] of commentPrefixes) {
    withRepo({ [`with${extension}`]: `${header(prefix)}x\n`, [`without${extension}`]: 'x\n' }, (dir) => {
      assert.deepEqual(paths(checkTrackedFiles(dir).findings), [`without${extension}`]);
    });
  }
});

test('a tracked source file added without the header is found; others are not', () => {
  const files = {
    'README.md': '# Title\n',
    'data.json': '{}\n',
    'requirements.txt': 'boto3==1.0.0\n',
    'pkg/__init__.py': '',
    'pkg/blank.py': '\n\n',
    'pkg/good.py': `${header('# ')}\nimport os\n`,
    'tool.sh': `#!/usr/bin/env bash\n${header('# ')}`,
    'lib/good.ts': `${header('// ')}export {};\n`,
    'docs/flow.mmd': `${header('%% ')}flowchart LR\n`,
    'pkg/test_new.py': '"""A test added without the header."""\n',
    'lib/new.ts': 'export const value = 1;\n',
    'lib/wrong-comment.ts': `${header('# ')}export {};\n`,
    '.github/workflows/new.yml': 'name: New\n',
    'run.sh': '#!/usr/bin/env bash\nset -e\n',
  };
  withRepo(files, (dir) => {
    writeFileSync(join(dir, 'untracked.py'), 'import os\n');
    const { findings, files: count } = checkTrackedFiles(dir);
    assert.deepEqual(paths(findings), [
      '.github/workflows/new.yml',
      'lib/new.ts',
      'lib/wrong-comment.ts',
      'pkg/test_new.py',
      'run.sh',
    ]);
    assert.equal(count, 11);
    for (const { problem } of findings) assert.match(problem, /^must begin with the lines /);
    assert.match(findings.find(({ path }) => path === 'lib/new.ts').problem, /"\/\/ Copyright Amazon\.com/);
  });
});

test('the check keeps no exception list: no file of this repository passes without its header', () => {
  assert.deepEqual(Object.keys(sourceHeaders).sort(), [
    'checkTrackedFiles',
    'commentPrefixFor',
    'commentPrefixes',
    'hasHeader',
    'headerLines',
  ]);
  // Nothing a caller passes lets a file through.
  withRepo({ 'old/without.py': 'import os\n' }, (dir) => {
    for (const extra of [new Set(['old/without.py']), ['old/without.py'], { known: new Set(['old/without.py']) }]) {
      assert.deepEqual(paths(checkTrackedFiles(dir, extra).findings), ['old/without.py']);
    }
  });
  // Nor does a list kept inside the module: every source file of this
  // repository, at its own path with its header taken off, is a finding.
  withRepo({}, (dir) => {
    const expected = [];
    for (const path of git(repo, 'ls-files', '-z').split('\0').filter(Boolean)) {
      const prefix = commentPrefixFor(path);
      if (!prefix || !existsSync(join(repo, path))) continue;
      const text = readFileSync(join(repo, path), 'utf8');
      if (text.trim() === '') continue;
      assert.ok(hasHeader(text, prefix), path);
      const lines = text.split('\n');
      lines.splice(lines[0].startsWith('#!') ? 1 : 0, 2);
      mkdirSync(dirname(join(dir, path)), { recursive: true });
      writeFileSync(join(dir, path), `${lines.join('\n')}\nx\n`);
      expected.push(path);
    }
    git(dir, 'add', '-A');
    assert.ok(expected.length > 100);
    assert.deepEqual(paths(checkTrackedFiles(dir).findings), expected.sort());
  });
});

test('a symlink and a file deleted from the working tree are not read', { skip: process.platform === 'win32' }, () => {
  withRepo({ 'good.py': header('# '), 'gone.py': 'import os\n' }, (dir) => {
    symlinkSync('good.py', join(dir, 'link.py'));
    git(dir, 'add', '-A');
    rmSync(join(dir, 'gone.py'));
    assert.deepEqual(checkTrackedFiles(dir), { findings: [], files: 1 });
  });
});

test('a directory that is not a repository throws instead of passing', () => {
  const dir = mkdtempSync(join(tmpdir(), 'source-headers-'));
  try {
    const saved = process.env.GIT_CEILING_DIRECTORIES;
    process.env.GIT_CEILING_DIRECTORIES = dirname(dir);
    try {
      assert.throws(() => checkTrackedFiles(dir), /unable to enumerate tracked files/);
    } finally {
      if (saved === undefined) delete process.env.GIT_CEILING_DIRECTORIES;
      else process.env.GIT_CEILING_DIRECTORIES = saved;
    }
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
});

test('every prefix ends with one space', () => {
  for (const [extension, prefix] of commentPrefixes) {
    assert.match(extension, /^\.[a-z]+$/);
    assert.match(prefix, /^\S+ $/);
  }
});

test('every tracked source file of this repository has the header', () => {
  const { findings, files } = checkTrackedFiles(repo);
  assert.deepEqual(findings, []);
  assert.ok(files > 100);
});

test('docs-integrity reports every finding of the check, and counts the files it read', () => {
  withRepo({}, (dir) => {
    // A copy of the tracked tree, so that docs-integrity's other checks pass;
    // these three by name, since this test may run before they are tracked.
    const tracked = git(repo, 'ls-files', '-z').split('\0').filter(Boolean);
    const own = ['scripts/docs-integrity.mjs', 'scripts/source-headers.mjs', 'scripts/identifier-scan.mjs'];
    for (const path of new Set([...tracked, ...own])) {
      if (!existsSync(join(repo, path))) continue;
      mkdirSync(dirname(join(dir, path)), { recursive: true });
      copyFileSync(join(repo, path), join(dir, path));
    }
    git(dir, 'add', '-A');
    const run = () => spawnSync(process.execPath, ['scripts/docs-integrity.mjs'], { cwd: dir, env, encoding: 'utf8' });
    const before = run();
    assert.equal(before.status, 0, before.stderr);
    const { files } = checkTrackedFiles(dir);
    assert.ok(files > 100);
    assert.ok(before.stdout.includes(`, ${files} source files checked for headers)`), before.stdout);

    // A tracked file that loses the header is found like a new one.
    const stripped = tracked.find((path) => path.endsWith('.py') && readFileSync(join(dir, path), 'utf8').startsWith(header('# ')));
    const text = readFileSync(join(dir, stripped), 'utf8');
    writeFileSync(join(dir, 'metering/tests/test_added.py'), 'import os\n');
    writeFileSync(join(dir, 'infra/lib/added.ts'), 'export {};\n');
    writeFileSync(join(dir, stripped), text.slice(header('# ').length));
    git(dir, 'add', '-A');
    const after = run();
    assert.equal(after.status, 1);
    assert.match(after.stderr, /docs-integrity: FAILED \(3 issues\)/);
    assert.match(after.stderr, /  - metering\/tests\/test_added\.py: source file must begin with the lines "# Copyright /);
    assert.match(after.stderr, /  - infra\/lib\/added\.ts: source file must begin with the lines "\/\/ Copyright /);
    assert.ok(after.stderr.includes(`  - ${stripped}: source file must begin with the lines "# Copyright `), after.stderr);
  });
});
