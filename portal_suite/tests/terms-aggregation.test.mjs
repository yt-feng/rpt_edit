import assert from 'node:assert/strict';
import {readFile} from 'node:fs/promises';
import test from 'node:test';

const html = await readFile(new URL('../site_src/terms.html', import.meta.url), 'utf8');
test('the terms describe publicly sourced aggregation and identify AI interpretations', () => {
  assert.match(html, /<html lang="en">/);
  assert.match(html, /id="information-aggregation"[\s\S]+publicly available information through web searches/);
  assert.match(html, /id="ai-analysis"[\s\S]+analyze information gathered from public websites/);
  assert.match(html, /Check material facts, quotations and dates against the original publication/);
  assert.match(html, /Last updated: December 16, 2026/);
});
test('source rights and membership terms remain without check-in features', () => {
  assert.match(html, /permission to copy or redistribute/);
  assert.match(html, /restricted report, the report’s access conditions still apply/);
  assert.match(html, /An active Sponsor membership includes access to eligible reports/);
  assert.match(html, /Points do not directly confer or convert into Sponsor membership status/);
  assert.doesNotMatch(html, /check-in|checking in/iu);
  assert.doesNotMatch(html, /All resources provided through this site are available through API access/);
});
