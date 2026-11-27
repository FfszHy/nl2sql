import assert from 'node:assert/strict';
import test from 'node:test';
import { buildChartModel, displayNumber, formatScalarResult, resultNumericColumns } from '../src/chart-model.js';

test('charts bind approved fields and preserve zero, no sample and negative values', () => {
  const result = { columns: ['month', 'ratio'], rows: [['Jan', 0], ['Feb', null], ['Mar', '-0.5']] };
  const spec = { type: 'line', x_column: 'month', y_column: 'ratio', tooltip: { renderMode: 'html' } };
  const model = buildChartModel(spec, result, 'ratio');
  assert.deepEqual(model.data, [['Jan', 0], ['Feb', null], ['Mar', '-0.5']]);
  assert.equal(model.ratio, true);
  assert.equal(Object.hasOwn(model, 'tooltip'), false);
  assert.equal(displayNumber(0, 'en-US', { ratio: true }), '0.00%');
});

test('unsupported charts, ambiguous column names and pie series with negative values are refused', () => {
  const result = { columns: ['label', 'value'], rows: [['One', -4], ['Two', 3]] };
  const fields = { x_column: 'label', y_column: 'value' };
  assert.equal(buildChartModel({ ...fields, type: 'custom' }, result), null);
  assert.equal(buildChartModel({ ...fields, type: 'pie' }, result), null);
  const duplicate = { columns: ['label', 'value', 'value'], rows: [['One', 1, 2]] };
  assert.equal(buildChartModel({ ...fields, type: 'bar' }, duplicate), null);
});

test('units are localized while precise values remain available from the original row', () => {
  assert.equal(displayNumber(25_000, 'zh-CN', { compact: true }), '2.5万');
  assert.equal(displayNumber(25_000, 'en-US', { compact: true }), '25K');
  assert.equal(displayNumber('9007199254740993', 'en-US'), '9,007,199,254,740,993');
  assert.equal(displayNumber('-9223372036854775808.23', 'en-US'), '-9,223,372,036,854,775,808.23');
  assert.equal(displayNumber('999.99999999999999999', 'en-US', { compact: true }), '999.99999999999999999');
  assert.equal(displayNumber('9999.99999999999999999', 'zh-CN', { compact: true }), '9,999.99999999999999999');
  assert.equal(displayNumber('0.1234567890123456789012345', 'en-US'), '0.1234567890123456789012345');
  assert.equal(displayNumber('1e-400', 'en-US'), '1E-400');
  assert.equal(displayNumber('1e-400', 'en-US', { ratio: true }), '1.00E-398%');
  assert.equal(displayNumber('1e309', 'en-US'), '1e309');
  assert.equal(displayNumber('1e309', 'en-US', { ratio: true }), '1E311%');
});

test('database column types identify numeric strings without interpreting text identifiers', () => {
  const meta = { summary_measure_column: 'amount', ratio_column: 'rate', chart_spec: { type: 'scatter', x_column: 'quantity', y_column: 'rate' } };
  assert.deepEqual([...resultNumericColumns({ numeric_columns: ['amount', 'quantity', 'rate'] }, meta)], ['amount', 'quantity', 'rate']);
  assert.equal(resultNumericColumns({ numeric_columns: ['amount'] }, meta).has('rate'), false);
  assert.equal(resultNumericColumns({ numeric_columns: [] }, meta).has('amount'), false);
  const legacy = resultNumericColumns({}, meta);
  assert.equal(legacy.has('amount'), true);
  assert.equal(legacy.has('quantity'), true);
  assert.equal(legacy.has('code'), false);
});

test('charts retain exact values for tooltips and refuse lossy coordinate collisions', () => {
  const fields = { type: 'line', x_column: 'month', y_column: 'total' };
  const result = { columns: ['month', 'total'], rows: [['A', '9007199254740993.23'], ['B', '9223372036854775807']] };
  assert.deepEqual(buildChartModel(fields, result).data, result.rows);
  const equivalents = { ...result, rows: [['A', '9007199254740992'], ['B', '9.0071992547409920e15']] };
  assert.deepEqual(buildChartModel(fields, equivalents).data, equivalents.rows);
  for (const value of ['9007199254740993', '1e-400', '1e309']) {
    assert.equal(buildChartModel(fields, { ...result, rows: [['A', '9007199254740992'], ['B', value]] }), null);
  }
  const scatter = { ...fields, type: 'scatter' };
  assert.equal(buildChartModel(scatter, { ...result, rows: [['9007199254740992', 1], ['9007199254740993', 2]] }), null);
});

test('scalar findings use the authorized measure and distinguish zero from no eligible sample', () => {
  const meta = { summary_measure_column: 'rate', ratio_column: 'rate', is_truncated: false };
  const result = { columns: ['numerator', 'denominator', 'rate'], rows: [[0, 8, '0']], is_truncated: false };
  assert.deepEqual(formatScalarResult(result, meta, 'en-US', 'No eligible sample'), { text: '0.00%', raw: '0' });
  assert.deepEqual(formatScalarResult({ ...result, rows: [[0, 0, null]] }, meta, 'en-US', 'No eligible sample'), { text: 'No eligible sample' });
  const total = { columns: ['total'], rows: [['25000.00']], is_truncated: false };
  const totalMeta = { summary_measure_column: 'total', is_truncated: false };
  assert.deepEqual(formatScalarResult(total, totalMeta, 'zh-CN', '无有效样本'), { text: '2.5万', raw: '25000.00' });
  assert.deepEqual(formatScalarResult(total, totalMeta, 'en-US', 'No eligible sample'), { text: '25K', raw: '25000.00' });
});

test('scalar findings suppress absent, ambiguous, incomplete or nonnumeric results', () => {
  const meta = { summary_measure_column: 'total', is_truncated: false };
  const result = { columns: ['total'], rows: [['7']], is_truncated: false };
  const unusable = [
    [result, { ...meta, summary_measure_column: 'missing' }],
    [result, { is_truncated: false }],
    [result, { ...meta, is_truncated: true }],
    [{ ...result, is_truncated: true }, meta],
    [{ ...result, rows: [] }, meta],
    [{ ...result, rows: [['7'], ['8']] }, meta],
    [{ ...result, rows: [['North']] }, meta],
    [{ ...result, rows: [[null]] }, meta],
    [{ ...result, columns: ['total', 'total'], rows: [['7', '8']] }, meta],
  ];
  for (const [data, info] of unusable) assert.equal(formatScalarResult(data, info, 'en-US', 'No eligible sample'), null);
});
