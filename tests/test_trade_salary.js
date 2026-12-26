const { test } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const html = fs.readFileSync(__dirname + '/../templates/index.html', 'utf8');

function setup(a, b) {
  const result = { style: {} };
  const ctx = vm.createContext({
    window: {},
    document: { getElementById: () => result, querySelectorAll: () => [] },
    tmRosterA: a, tmRosterB: b, tmNameA: 'A', tmNameB: 'B',
    tmTotalA: 0, tmTotalB: 0, TM_HARD_CAP: 85000000,
    tmPicksA: [], tmPicksB: [], tmRPA: 0, tmRPB: 0,
    tmGetSelected: side => (side === 'A' ? a : b).map(salary => ({ name: side, salary })),
    tmGetVetMinTotal: () => 0, tmGetSideAbbr: side => side, tmPickTradeErrors: () => [],
    result,
  });
  for (const name of ['tmSalaryWindow', 'fmtSal', 'validateTradeMatch', 'tfFindCombos']) {
    vm.runInContext(html.match(new RegExp('function ' + name + '[(][^]*?^}', 'm'))[0], ctx);
  }
  return ctx;
}

test('matching allows $100,000 once per package and reports the exact shortfall', () => {
  const valid = setup([4500000, 1200000], [8650000]);
  valid.validateTradeMatch();
  assert.match(valid.result.innerHTML, /Trade Appears Valid/);
  assert.match(valid.result.innerHTML, /MLE\/LLE players can be traded immediately/);
  const invalid = setup([8650001], [4500000, 1200000]);
  invalid.validateTradeMatch();
  assert.match(invalid.result.innerHTML, /B needs to add at least \$1 more/);
});

test('finder includes both endpoints and rounds fractional limits inward', () => {
  const ctx = setup([], []);
  const { minIn, maxIn } = ctx.tmSalaryWindow(1000001);
  assert.equal(minIn, 600001);
  assert.equal(maxIn, 1600001);
  const players = [600000, 600001, 1600001, 1600002].map(salary => ({ salary }));
  const matches = ctx.tfFindCombos(players, minIn, maxIn);
  assert.deepEqual(Array.from(matches.filter(m => m.length === 1), m => m[0].salary), [600001, 1600001]);
});
