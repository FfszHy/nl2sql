const types = new Set(['bar', 'line', 'scatter', 'pie']);
const decimalLiteral = /^[+-]?(?:\d+(?:\.\d+)?|\.\d+)(?:e[+-]?\d+)?$/i;

export const chartLimit = 250;

export function isNumeric(value) {
  return typeof value === 'number' ? Number.isFinite(value) : typeof value === 'string' && decimalLiteral.test(value);
}

function decimalParts(value) {
  const [coefficient, exponent = '0'] = String(value).split(/[eE]/);
  const [whole, fraction = ''] = coefficient.replace(/^[+-]/, '').split('.');
  const allDigits = whole + fraction;
  const first = allDigits.search(/[1-9]/);
  if (first === -1) return { digits: '0', order: -Infinity, negative: false };
  return {
    digits: allDigits.slice(first).replace(/0+$/, ''),
    order: Number(exponent) + whole.length - first - 1,
    negative: coefficient.startsWith('-'),
  };
}

function hasUsableCoordinates(values) {
  const byCoordinate = new Map();
  for (const value of values) {
    if (value === null) continue;
    const coordinate = Number(value);
    const { digits, order, negative } = decimalParts(value);
    if (!Number.isFinite(coordinate) || (coordinate === 0 && digits !== '0')) return false;
    const exact = `${negative ? '-' : ''}${digits}e${order}`;
    if (byCoordinate.has(coordinate) && byCoordinate.get(coordinate) !== exact) return false;
    byCoordinate.set(coordinate, exact);
  }
  return true;
}

export function columnIndex(columns, name) {
  if (typeof name !== 'string') return -1;
  const index = columns.indexOf(name);
  return columns.lastIndexOf(name) === index ? index : -1;
}

export function resultNumericColumns(result, meta) {
  if (Array.isArray(result.numeric_columns)) return new Set(result.numeric_columns);
  // In-flight results from before numeric column metadata use their existing measure and chart bindings.
  return new Set([
    meta.numerator_column, meta.denominator_column, meta.ratio_column, meta.summary_measure_column,
    meta.chart_spec?.y_column, meta.chart_spec?.type === 'scatter' ? meta.chart_spec.x_column : undefined,
  ]);
}

export function buildChartModel(spec, result, ratioColumn) {
  if (!spec || !types.has(spec.type)) return null;
  const x = columnIndex(result.columns, spec.x_column);
  const y = columnIndex(result.columns, spec.y_column);
  if (x < 0 || y < 0 || x === y) return null;

  const scatter = spec.type === 'scatter';
  const data = result.rows.slice(0, chartLimit).map((row) => [
    scatter ? isNumeric(row[x]) ? row[x] : null : label(row[x]),
    isNumeric(row[y]) ? row[y] : null,
  ]);
  const pairs = data.filter(([xValue, yValue]) => xValue !== null && yValue !== null);
  if (pairs.length === 0) return null;
  if (spec.type === 'pie' && (pairs.some(([, yValue]) => yValue < 0) || !pairs.some(([, yValue]) => yValue > 0))) return null;
  // ECharts uses floating-point coordinates. Suppress a chart that would merge different values or hide a nonzero value.
  const plotted = spec.type === 'line' || spec.type === 'bar' ? data : pairs;
  if (!hasUsableCoordinates(plotted.map(([, value]) => value))) return null;
  if (scatter && !hasUsableCoordinates(plotted.map(([value]) => value))) return null;

  return {
    type: spec.type,
    title: typeof spec.title === 'string' ? label(spec.title) : '',
    xName: label(result.columns[x]),
    yName: label(result.columns[y]),
    ratio: result.columns[y] === ratioColumn,
    truncated: result.rows.length > chartLimit,
    data: plotted,
  };
}

function label(value) {
  if (!['string', 'number', 'boolean'].includes(typeof value)) return null;
  return String(value).replace(/[{}\r\n\t]/g, ' ').slice(0, 160);
}

export function displayNumber(value, locale, { ratio = false, compact = false } = {}) {
  if (!isNumeric(value)) return String(value);
  const { digits, order, negative } = decimalParts(value);
  if (!Number.isFinite(Number(value))) {
    if (!ratio) return String(value);
    const significand = digits.length === 1 ? digits : `${digits[0]}.${digits.slice(1)}`;
    return `${negative ? '-' : ''}${significand}E${order + 2}%`;
  }
  if (ratio) {
    const notation = digits !== '0' && order < -4 ? 'scientific' : 'standard';
    return new Intl.NumberFormat(locale, {
      style: 'percent', notation, minimumFractionDigits: 2, maximumFractionDigits: 2,
    }).format(digits === '0' ? 0 : value);
  }
  const compactOrder = /^zh\b/i.test(locale) ? 4 : 3;
  if (compact && order >= compactOrder) {
    return new Intl.NumberFormat(locale, { notation: 'compact', maximumFractionDigits: 2 }).format(value);
  }
  const notation = digits !== '0' && order < -20 ? 'scientific' : 'standard';
  const maximumFractionDigits = Math.max(0, digits.length - (notation === 'scientific' ? 1 : order + 1));
  if (digits === '0') return new Intl.NumberFormat(locale).format(0);
  return maximumFractionDigits > 100 ? String(value) : new Intl.NumberFormat(locale, { notation, maximumFractionDigits }).format(value);
}

export function formatScalarResult(result, meta, locale, noSample) {
  if (result.is_truncated !== false || meta.is_truncated !== false || result.rows.length !== 1) return null;
  const index = columnIndex(result.columns, meta.summary_measure_column);
  if (index < 0) return null;
  const ratio = meta.summary_measure_column === meta.ratio_column;
  const value = result.rows[0][index];
  if (value === null && ratio) return { text: noSample };
  return isNumeric(value) ? { text: displayNumber(value, locale, { ratio, compact: !ratio }), raw: String(value) } : null;
}
