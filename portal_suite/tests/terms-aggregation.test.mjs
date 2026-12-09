import assert from 'node:assert/strict';
import {readFile} from 'node:fs/promises';
import test from 'node:test';

const html = await readFile(new URL('../site_src/terms.html', import.meta.url), 'utf8');
test('the terms describe publicly sourced aggregation and identify AI interpretations', () => {
  assert.match(html, /<html lang="en">/);
  assert.match(html, /id="information-aggregation"[\s\S]+publicly available information through web searches/);
  assert.match(html, /id="ai-analysis"[\s\S]+analyze information gathered from public websites/);
  assert.match(html, /Check material facts, quotations and dates against the original publication/);
  assert.match(html, /Last updated: December 9, 2026/);
});
test('source rights, member restrictions and the end of check-in downloads are explicit', () => {
  assert.match(html, /permission to copy or redistribute/);
  assert.match(html, /restricted report, the report’s access conditions still apply/);
  assert.match(html, /check-in points does not unlock a report download/);
  assert.doesNotMatch(html, /All resources provided through this site are available through API access/);
});
