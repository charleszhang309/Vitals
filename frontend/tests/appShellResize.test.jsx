import { readFileSync } from 'node:fs';
import postcss from 'postcss';
import { expect, it } from 'vitest';

it('fills the viewport with the shell grid without a percentage minimum on main content', () => {
  const styles = postcss.parse(readFileSync('src/styles.css', 'utf8'));
  const shell = {};
  styles.walkRules('.app-layer:has(> .app-header)', rule => {
    rule.walkDecls(decl => { shell[decl.prop] = decl.value; });
  });
  expect(shell).toMatchObject({
    display: 'grid',
    'grid-template-rows': 'auto 1fr',
    'min-height': '100dvh',
  });
  styles.walkRules('.app-header + .main-content', rule => {
    rule.walkDecls('min-height', decl => expect(decl.value).not.toContain('%'));
  });
});
